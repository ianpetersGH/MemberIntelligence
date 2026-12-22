"""Everything that *reads* an education record (issue #256 §3.2, §5).

:mod:`mip_contracts.education` is the vocabulary and the payload. This module is the read
side: the per-profile anchoring test the mapper rail needs, the attendance phrasing a
dossier may use, and the coverage report that is this issue's real deliverable.

It lives in ``contracts`` for the same reason :mod:`mip_contracts.role_projection` does —
the component dependency rail (Architecture E.1) lets ``assembler``, ``workbench`` and
``research`` each depend on ``contracts`` and on no other component, so a projection all
three must agree on cannot live in any one of them.

Three properties are the point of the module:

* **Nothing is projected onto a person that a source did not put there.** There is no
  function here that turns a graduation year into an attendance span. The closest thing to
  one is :func:`attendance_phrase`, which prints ``graduated 2008`` when that is what the
  record says, and prints an estimate as an estimate when a producer has recorded one
  explicitly.
* **An anchor belonging to one profiled adult does not anchor another.** ADR-0023 §5 makes
  the anchor set per profile, and :func:`anchor_matches_profile` compares token sets the
  way :func:`~mip_contracts.regional.names_holder` does: it splits when unsure, because a
  false split costs a record its attachment and a false merge attaches one adult's degree
  to the other adult's profile.
* **The coverage report counts outcomes, never quality.** It reports how often education
  was sourceable and it makes no recommendation; #261's gate reads the numbers. Refusals
  under the identity-anchoring rule are counted **separately** from "not found", because
  conflating them would overstate coverage, and missingness is reported against R1
  researchability so #259 and #261 can see whether coverage skews toward subjects with
  published bios — which spec §5.1 predicts and names as this issue's likeliest harm.
* **A coverage number is route-bound and never renders without its route and frozen
  backend label** (ADR-0025 §7.2; issues #304 and #318). Coverage measures *how often
  research finds a subject's education*, so the backend is substantially the thing being
  measured. Every :class:`ProfileEducationOutcome` carries both values from its run's
  frozen snapshot, and the report renders their joint counts. A cohort split by remote
  fallback or by a configuration change therefore cannot render as though one route and
  backend produced all of it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from .education import (
    EducationDateBasis,
    EducationRecordDetail,
    EducationSourceKind,
)
from .enums import FootprintVerdict
from .evaluation import EvaluationExecutionSnapshot
from .evidence import EvidenceRecord
from .ids import HouseholdId, PersonId
from .name_forms import name_tokens as _tokens

_PUNCTUATION = re.compile(r"[^0-9a-z]+")
_APOSTROPHES = re.compile(r"[’'`]")

#: How :class:`~mip_contracts.education.EducationSourceKind` collapses into spec §5.2's
#: four report buckets. Stored as data so the report and its tests read one mapping rather
#: than two copies of a ``match`` statement.
REPORT_SOURCE_BUCKETS: dict[EducationSourceKind, str] = {
    EducationSourceKind.firm_or_company_bio: "firm_bio",
    EducationSourceKind.news_profile: "news_profile",
    EducationSourceKind.university_or_alumni_publication: "university_publication",
    EducationSourceKind.conference_bio: "other",
    EducationSourceKind.other_public_page: "other",
}

#: The four buckets, in report order.
REPORT_SOURCE_BUCKET_ORDER: tuple[str, ...] = (
    "firm_bio",
    "news_profile",
    "university_publication",
    "other",
)

#: R1 verdicts that say the public web had something to find about this person. Used only
#: to *stratify* the missingness figure — a profile with no findable footprint and no
#: education is a different observation from one with a substantial footprint and none, and
#: neither of them is a negative fact about anybody (spec §5.1; FR8).
RESEARCHABLE_VERDICTS: frozenset[FootprintVerdict] = frozenset(
    {FootprintVerdict.substantial, FootprintVerdict.thin}
)


class ExecutionRoute(StrEnum):
    """Which execution route produced one profiled adult's education outcome (#304).

    The vocabulary is closed, and it is closed **on the pair the immutable execution
    snapshot already freezes** — ``EvaluationExecutionSnapshot.execution``
    (:class:`~mip_contracts.enums.LLMExecutionKind`) crossed with
    ``EvaluationExecutionSnapshot.profile``
    (:class:`~mip_contracts.enums.EvaluationProfile`). Use :func:`execution_route_of` to
    carry the value across from a snapshot rather than re-deriving it from config, an
    environment variable, or what a run "should" have used: the snapshot is the record of
    what was actually frozen before queueing, and it is the only honest source.

    ``local`` has no profile suffix because the profile genuinely does not vary it. The
    profile catalog resolves *any* local run to the single ``local`` config key
    (``mip_orchestrator.evaluation_runtime.EvaluationProfileCatalog.resolve``), so the
    Low/Medium/High selector is inert on the local route — a GPT-only profile, as ADR-0025
    §7.2 describes it. Recording ``local_medium`` would name a distinction that does not
    exist.

    ``remote_high`` is kept distinct from ``remote_medium`` even though ``high`` currently
    resolves to ``mid`` by ``alias_of`` in ``config.yaml``. The alias is a configuration
    fact that a later quality-first route is expected to remove; the operator's recorded
    choice is not.
    """

    local = "local"
    remote_low = "remote_low"
    remote_medium = "remote_medium"
    remote_high = "remote_high"


#: Report order for :class:`ExecutionRoute`, so a mixed cohort renders deterministically
#: and in the order an operator reads the workbench control, rather than alphabetically.
EXECUTION_ROUTE_ORDER: tuple[ExecutionRoute, ...] = (
    ExecutionRoute.local,
    ExecutionRoute.remote_low,
    ExecutionRoute.remote_medium,
    ExecutionRoute.remote_high,
)


#: Backend labels whose meaning is known to this version of the coverage contract. Frozen
#: snapshots may contain newer provider values; those are retained verbatim and flagged as
#: unrecognised rather than rewritten or discarded.
KNOWN_SEARCH_BACKENDS: frozenset[str] = frozenset(
    {
        "provider_native",
        "gateway_web_plugin",
        "codex_web_search_live",
        "codex_web_search_indexed",
        "codex_web_search_cached",
    }
)

UNKNOWN_SEARCH_BACKEND = "unknown"


def execution_route_of(execution: str, profile: str) -> ExecutionRoute:
    """Carry an :class:`ExecutionRoute` across from a frozen execution snapshot.

    Call it with the snapshot's own two fields —
    ``execution_route_of(snapshot.execution, snapshot.profile)`` — and nothing else. Both
    are frozen before the run is queued and no worker consults the environment afterwards,
    which is precisely why they are the values a coverage number may be labelled with.

    ``profile`` is ignored on the local route, and required to be a real profile name on a
    remote one. An unrecognised value raises rather than defaulting: a route guessed wrong
    is worse than a run that stops, because the number it labels outlives the guess.
    """
    if execution == "local":
        return ExecutionRoute.local
    if execution != "remote":
        raise ValueError(
            f"{execution!r} is not an execution kind an evaluation snapshot records; "
            "expected 'local' or 'remote' (LLMExecutionKind)"
        )
    try:
        return ExecutionRoute(f"remote_{profile}")
    except ValueError as exc:
        raise ValueError(
            f"{profile!r} is not a profile an evaluation snapshot records; expected "
            "'low', 'medium' or 'high' (EvaluationProfile)"
        ) from exc


def _frozen_config(snapshot: EvaluationExecutionSnapshot) -> dict[str, object]:
    """Decode a historic config envelope without validating it as today's config model."""
    try:
        value = json.loads(snapshot.config_json)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _nested_mapping(value: object, key: str) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    nested = value.get(key)
    return nested if isinstance(nested, dict) else {}


def search_backend_label(
    snapshot: EvaluationExecutionSnapshot, *, task: str = "research_r2"
) -> tuple[str, bool]:
    """Return the backend label frozen for ``task`` and whether it is recognised.

    The snapshot is the only input. Remote runs carry the label on their resolved task
    route. Local runs carry the Codex search mode in the snapshot's config envelope; if a
    historic envelope predates that field, the label remains ``unknown``. In particular,
    this function never substitutes today's default search mode.
    """
    route = next((route for route in snapshot.routes if route.task.value == task), None)
    if route is None:
        return UNKNOWN_SEARCH_BACKEND, False

    if snapshot.execution == "local":
        frozen = _frozen_config(snapshot)
        components = _nested_mapping(frozen, "components")
        llm = _nested_mapping(components, "llm")
        codex_cli = _nested_mapping(llm, "codex_cli")
        search_mode = codex_cli.get("search_mode")
        if not isinstance(search_mode, str) or not search_mode.strip():
            return UNKNOWN_SEARCH_BACKEND, False
        label = f"codex_web_search_{search_mode}"
    else:
        frozen_backend = route.search_backend
        if not frozen_backend or not frozen_backend.strip():
            return UNKNOWN_SEARCH_BACKEND, False
        label = frozen_backend

    return label, label in KNOWN_SEARCH_BACKENDS


def panel_search_backend_label(snapshot: EvaluationExecutionSnapshot) -> str | None:
    """Return separately frozen R2-panel provenance when the panel was explicitly enabled."""
    frozen = _frozen_config(snapshot)
    app = _nested_mapping(frozen, "app")
    research = _nested_mapping(app, "research")
    if research.get("panel_enabled") is not True:
        return None
    route = next(
        (route for route in snapshot.routes if route.task.value == "research_r2_panel"), None
    )
    if route is None or not route.search_backend or not route.search_backend.strip():
        return UNKNOWN_SEARCH_BACKEND
    return route.search_backend


class EducationOutcome(StrEnum):
    """What happened when one profiled adult's education was researched (spec §5.2).

    ``refused_identity_not_anchored`` is deliberately its own member and never folded into
    ``not_found``. They are different facts about the world: the first says the sources
    named a school and could not tie it to this person, the second says no source named a
    school at all. A report that added them together would say coverage was worse than it
    is, and — worse — would hide how often the anchoring rule is doing work.
    """

    found = "found"
    refused_identity_not_anchored = "refused_identity_not_anchored"
    not_found = "not_found"


def education_records(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """The records carrying an education detail, in the order supplied."""
    return tuple(record for record in records if isinstance(record.detail, EducationRecordDetail))


def education_details(records: Iterable[EvidenceRecord]) -> tuple[EducationRecordDetail, ...]:
    return tuple(
        record.detail for record in records if isinstance(record.detail, EducationRecordDetail)
    )


def institutions(records: Iterable[EvidenceRecord]) -> tuple[str, ...]:
    """The distinct institution keys these records touch, in first-seen order.

    Keys rather than a number, for the reason :func:`~mip_contracts.role_projection.organizations`
    returns keys: "how many schools" is a derived feature, a number is one step from a
    feature, and #259 owns whether any education-derived feature is admitted at all.
    """
    seen: dict[str, None] = {}
    for detail in education_details(records):
        seen.setdefault(detail.institution_key, None)
    return tuple(seen)


def anchor_matches_profile(detail: EducationRecordDetail, profile_anchors: Collection[str]) -> bool:
    """Whether the anchor this record names is one **this** profile owns (spec §3.2).

    Under ADR-0023 §5 the anchor set is per profile — the split PR #281 made for names —
    so an anchor belonging to another profiled adult does not anchor this one. A firm bio
    that ties a degree to "Tamarack Capital" anchors the founder's profile and says nothing
    whatever about her husband's, and letting it anchor his is the #280 contamination class
    arriving through a different door.

    The comparison is over **token sets**, like
    :func:`~mip_contracts.regional.names_holder`, and it requires one side's tokens to
    contain the other's with at least two tokens on both sides. So it splits rather than
    merges when it is unsure: "Tamarack Capital" does not match "Tamarack", and a
    single-token anchor matches nothing at all. Shared name-form tokenization keeps
    initials and suffixes as optional tokens, allowing an omitted modifier while preserving
    contradictory-modifier negatives. A false split leaves an education record
    attached to the household instead of a profile, which a reviewer can see; a false merge
    puts one adult's degree on the other's dossier, which nobody can.
    """
    anchor = _tokens(detail.identity_anchor.value)
    if len(anchor) < 2:
        return False
    return any(
        len(candidate) >= 2 and (candidate <= anchor or anchor <= candidate)
        for candidate in (_tokens(value) for value in profile_anchors)
    )


def profile_attachment_refusal(
    detail: EducationRecordDetail, *, profile_anchors: Collection[str]
) -> str | None:
    """The reason this record may not attach to this profile, or ``None`` (spec §3.2).

    The mapper half of the identity-anchoring rule. A claim whose anchor this profile does
    not own is **never silently accepted**: it is retained as an evidence record with a
    non-scoring eligibility and an explicit attachment reason, attached to the household
    and naming no person, exactly as an unanchored claim would be. Returning the reason
    rather than raising is what lets the caller retain the evidence instead of losing it.
    """
    if anchor_matches_profile(detail, profile_anchors):
        return None
    return "education_identity_not_anchored_to_profile"


def attendance_phrase(detail: EducationRecordDetail) -> str:
    """What a render may say about this record's dates, and nothing more (spec §5.1).

    Four shapes and no fifth:

    * a **stated span** prints as a span — ``attended 2004–2008``;
    * a **stated open end** prints open — ``attended from 2004`` — because the source left
      it open and closing it would be the manufactured interval Ground Rule 4 refuses;
    * a **graduation year alone** prints as a graduation year — ``graduated 2008`` — and
      never as a span. This is the whole of Ground Rule 4 in one branch;
    * an **estimated** span says so in the phrase itself, before the years, so a reader who
      reads five words rather than fifteen still knows what they are looking at.

    A record with no year at all returns the empty string. Silence is honest here; "dates
    not established" as a rendered clause would make an ordinary bio look deficient, which
    is precisely the framing spec §5.1 forbids.
    """
    start, end = detail.attendance_start_year, detail.attendance_end_year
    if start is None and end is None:
        if detail.graduation_year is None:
            return ""
        return f"graduated {detail.graduation_year}"
    if start is not None and end is not None:
        span = f"attended {start}–{end}"
    elif start is not None:
        span = f"attended from {start}"
    else:
        span = f"attended until {end}"
    if detail.date_basis is EducationDateBasis.estimated:
        return (
            f"estimated {span}, projected from a stated graduation year of "
            f"{detail.graduation_year} and not stated by the source"
        )
    return span


def degree_phrase(detail: EducationRecordDetail) -> str:
    """The institution, division and program, exactly as the sources word them.

    No level ordering and no adjective: this function will not call a school selective, a
    degree advanced or a program prestigious, because there is no field on the payload that
    would support any of the three and no consumer that is allowed to want them (spec
    Ground Rule 8).
    """
    parts = [detail.subtype.value.replace("_", " ")]
    if detail.degree_or_program:
        parts.append(detail.degree_or_program)
    where = detail.institution_name
    if detail.school_or_division:
        where = f"{detail.school_or_division}, {where}"
    return f"{' — '.join(parts)} — {where}"


# --------------------------------------------------------------------------------------
# The coverage report (spec §5.2)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ProfileEducationOutcome:
    """One profiled adult's education outcome, as the coverage report's input row.

    ``identity_refusals`` counts education targets the research pass located and refused
    under the §3.2 anchoring rule. It is supplied by the producer rather than derived from
    the records, because a refusal by definition leaves no education record behind — and a
    report that could only count what was stored could never count what was refused.

    ``execution_route`` is required and has no default, deliberately (#304). A default
    would be a guess about which search backend found — or failed to find — this adult's
    education, and there is no safe direction to guess in: defaulting to remote mislabels a
    $0 local run, defaulting to local mislabels a paid production one. The route is carried
    per **profile** rather than per cohort because the remote fallback is authorized
    mid-run (#308), so an unavailable local CLI can legitimately move part of a cohort onto
    a second route without a second authorization.
    """

    household_id: HouseholdId
    person_id: PersonId
    #: The R1 verdict for this profiled adult, which is what "researchability" means here.
    footprint: FootprintVerdict
    #: The route this adult's research actually ran on, carried from the frozen execution
    #: snapshot via :func:`execution_route_of`.
    execution_route: ExecutionRoute
    #: Backend label carried from this run's frozen snapshot. Required for the same reason
    #: as ``execution_route``: any default would describe today's configuration as history.
    search_backend: str
    #: This profile's own education records. Never another profile's (ADR-0023 §5).
    records: tuple[EvidenceRecord, ...] = ()
    identity_refusals: int = 0
    search_backend_recognised: bool = True
    #: Panel provenance stays separate from the R2 label it reviewed.
    panel_search_backend: str | None = None
    #: Frozen backend labels for R1/R2/R4, retained separately for #430 comparisons.
    route_backends: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.identity_refusals < 0:
            raise ValueError("identity_refusals counts refusals; it is never negative")
        object.__setattr__(
            self,
            "search_backend_recognised",
            self.search_backend in KNOWN_SEARCH_BACKENDS,
        )
        for record in self.records:
            if record.person_id != self.person_id:
                raise ValueError(
                    f"record {record.record_id!r} attaches to {record.person_id!r} and not "
                    f"to {self.person_id!r}: one profile's coverage is counted from its own "
                    "records alone (ADR-0023 §5)"
                )

    @property
    def details(self) -> tuple[EducationRecordDetail, ...]:
        return education_details(self.records)

    @property
    def outcome(self) -> EducationOutcome:
        if self.details:
            return EducationOutcome.found
        if self.identity_refusals:
            return EducationOutcome.refused_identity_not_anchored
        return EducationOutcome.not_found

    @property
    def is_researchable(self) -> bool:
        return self.footprint in RESEARCHABLE_VERDICTS


@dataclass(frozen=True)
class EducationCoverage:
    """The measured coverage of one live cohort (spec §5.2).

    Every field is a count of something observed. There is no rate that divides by a number
    the cohort does not contain, no score, and no recommendation: this report supplies the
    numbers #261's go/no-go reads and takes no position on what they mean.

    Route provenance is a **set with counts**, not a scalar (#304). There is deliberately no
    ``EducationCoverage.execution_route`` singular field: a cohort whose profiles ran on two
    routes has no single route, and a field that had to hold one would either lie or need a
    ``mixed`` sentinel that discards the counts. :attr:`profiles_by_route` holds the whole
    truth for a single-route cohort and a mixed one alike, and
    :func:`coverage_provenance_line` is the one renderer of it.
    """

    profiles: int
    households: int
    records: int
    profiles_with_records: int
    profiles_with_no_records: int
    identity_refusals: int
    profiles_refused_on_identity: int
    stated_dates: int
    estimated_dates: int
    no_dates: int
    #: Distinct institution keys across the cohort, for context only. Cohort-level and
    #: never a per-profile feature: "how many schools this person went to" is exactly the
    #: derived quantity #259 owns admission of (spec Ground Rule 8).
    institutions_named: int
    by_source_bucket: dict[str, int]
    #: ``(researchable, has_education)`` → profile count. The missingness-by-researchability
    #: cross-tab spec §5.1 predicts will skew, kept as a raw 2×2 rather than a single ratio
    #: so a reader can see the cells the ratio would have hidden.
    missingness_by_researchability: dict[tuple[bool, bool], int]
    #: :class:`ExecutionRoute` → how many of this cohort's profiles that route produced.
    #: One entry means a single-route cohort; two or more means the authorized mid-run
    #: remote fallback moved part of the cohort, and the report must say so (#304, #308).
    profiles_by_route: dict[ExecutionRoute, int]
    #: Frozen R2 backend label → profiles. ``unknown`` is included, keeping the denominator
    #: whole when an older snapshot predates backend recording.
    profiles_by_backend: dict[str, int]
    #: Joint counts preserve which backend each route actually used across config changes.
    profiles_by_route_backend: dict[tuple[ExecutionRoute, str], int]
    #: Profiles whose frozen config explicitly enabled the R2 panel.
    panel_profiles: int
    #: Panel backend → profile count; separate from the R2 backend counts above.
    panel_profiles_by_backend: dict[str, int]

    def __post_init__(self) -> None:
        if any(count <= 0 for count in self.profiles_by_route.values()):
            raise ValueError(
                "profiles_by_route counts profiles a route produced; a route that produced "
                "none is absent from the mapping rather than present with a zero"
            )
        if any(count <= 0 for count in self.profiles_by_backend.values()):
            raise ValueError("profiles_by_backend omits backend labels with zero profiles")
        if any(count <= 0 for count in self.profiles_by_route_backend.values()):
            raise ValueError(
                "profiles_by_route_backend omits route/backend pairs with zero profiles"
            )
        if any(count <= 0 for count in self.panel_profiles_by_backend.values()):
            raise ValueError("panel backend counts omit labels with zero profiles")
        counted = sum(self.profiles_by_route.values())
        if counted != self.profiles:
            raise ValueError(
                f"profiles_by_route accounts for {counted} of {self.profiles} profiles: "
                "every profiled adult was researched on exactly one route, so a coverage "
                "number with unattributed profiles is not route-labelled at all (#304)"
            )
        backend_counted = sum(self.profiles_by_backend.values())
        if backend_counted != self.profiles:
            raise ValueError(
                f"profiles_by_backend accounts for {backend_counted} of {self.profiles} "
                "profiles: unknown labels belong under the 'unknown' key"
            )
        provenance_counted = sum(self.profiles_by_route_backend.values())
        if provenance_counted != self.profiles:
            raise ValueError(
                f"profiles_by_route_backend accounts for {provenance_counted} of "
                f"{self.profiles} profiles"
            )
        if self.panel_profiles != sum(self.panel_profiles_by_backend.values()):
            raise ValueError("panel_profiles must equal its separately labelled backend counts")
        if self.panel_profiles > self.profiles:
            raise ValueError("panel_profiles cannot exceed the measured profile count")
        for route, count in self.profiles_by_route.items():
            joint_count = sum(
                pair_count
                for (pair_route, _backend), pair_count in self.profiles_by_route_backend.items()
                if pair_route is route
            )
            if joint_count != count:
                raise ValueError("joint provenance counts must reproduce profiles_by_route")
        for backend, count in self.profiles_by_backend.items():
            joint_count = sum(
                pair_count
                for (_route, pair_backend), pair_count in self.profiles_by_route_backend.items()
                if pair_backend == backend
            )
            if joint_count != count:
                raise ValueError("joint provenance counts must reproduce profiles_by_backend")

    @property
    def execution_routes(self) -> tuple[ExecutionRoute, ...]:
        """The routes that produced this cohort, in :data:`EXECUTION_ROUTE_ORDER`."""
        return tuple(route for route in EXECUTION_ROUTE_ORDER if route in self.profiles_by_route)

    @property
    def search_backends(self) -> tuple[str, ...]:
        """The distinct frozen R2 backend labels, in first-outcome order."""
        return tuple(self.profiles_by_backend)

    @property
    def is_mixed_route(self) -> bool:
        """Whether more than one route produced this cohort."""
        return len(self.profiles_by_route) > 1


def education_coverage(outcomes: Sequence[ProfileEducationOutcome]) -> EducationCoverage:
    """Measure one cohort. Pure: it counts what it is given and researches nothing.

    The date split is counted **per record**, not per profile, because a profile with a
    stated undergraduate span and an estimated graduate one is one of each and rounding it
    to "stated" would overstate exactly the thing Ground Rule 4 cares about. The three
    buckets partition the records: every record has a stated year, an estimated span, or no
    year at all, and no record is in two of them.

    The route tally is counted **per profile**, from each outcome's own carried route, so a
    cohort that hit the authorized mid-run remote fallback arrives here already split and
    is never collapsed to whichever route the run started on (#304, #308).
    """
    details = [detail for outcome in outcomes for detail in outcome.details]
    buckets = dict.fromkeys(REPORT_SOURCE_BUCKET_ORDER, 0)
    for detail in details:
        buckets[REPORT_SOURCE_BUCKETS[detail.source_kind]] += 1

    cross_tab: dict[tuple[bool, bool], int] = {
        (True, True): 0,
        (True, False): 0,
        (False, True): 0,
        (False, False): 0,
    }
    for outcome in outcomes:
        cross_tab[(outcome.is_researchable, bool(outcome.details))] += 1

    by_route: dict[ExecutionRoute, int] = {}
    by_backend: dict[str, int] = {}
    by_route_backend: dict[tuple[ExecutionRoute, str], int] = {}
    panel_by_backend: dict[str, int] = {}
    for outcome in outcomes:
        by_route[outcome.execution_route] = by_route.get(outcome.execution_route, 0) + 1
        by_backend[outcome.search_backend] = by_backend.get(outcome.search_backend, 0) + 1
        provenance = (outcome.execution_route, outcome.search_backend)
        by_route_backend[provenance] = by_route_backend.get(provenance, 0) + 1
        if outcome.panel_search_backend is not None:
            panel_by_backend[outcome.panel_search_backend] = (
                panel_by_backend.get(outcome.panel_search_backend, 0) + 1
            )

    keys = {detail.institution_key for detail in details}
    return EducationCoverage(
        profiles=len(outcomes),
        households=len({outcome.household_id for outcome in outcomes}),
        records=len(details),
        profiles_with_records=sum(1 for outcome in outcomes if outcome.details),
        profiles_with_no_records=sum(1 for outcome in outcomes if not outcome.details),
        identity_refusals=sum(outcome.identity_refusals for outcome in outcomes),
        profiles_refused_on_identity=sum(
            1
            for outcome in outcomes
            if outcome.outcome is EducationOutcome.refused_identity_not_anchored
        ),
        stated_dates=sum(1 for detail in details if detail.has_stated_year),
        estimated_dates=sum(1 for detail in details if detail.is_estimated),
        no_dates=sum(1 for detail in details if not detail.has_any_year),
        institutions_named=len(keys),
        by_source_bucket=buckets,
        missingness_by_researchability=cross_tab,
        profiles_by_route=by_route,
        profiles_by_backend=by_backend,
        profiles_by_route_backend=by_route_backend,
        panel_profiles=sum(panel_by_backend.values()),
        panel_profiles_by_backend=panel_by_backend,
    )


#: Every rendering of the provenance line starts with this, in every route case, so a
#: consumer checking that a report is route-labelled has one string to look for and no
#: branch to reproduce.
PROVENANCE_LINE_PREFIX = "**Execution route:**"


def coverage_provenance_line(coverage: EducationCoverage) -> str:
    """The one line naming the route(s) and backend(s) that produced this number (#304).

    Three shapes, and the shape is chosen by the data rather than by an argument:

    * **single route** — ``local`` · ``codex_web_search_live`` · all 16 profiles;
    * **mixed** — the word ``mixed``, then every route with its backend and its profile
      count. A cohort split by the authorized mid-run remote fallback (#308) therefore
      cannot render as though one route produced all of it, which is the exact failure
      ADR-0025 §7.2's condition exists to prevent;
    * **empty cohort** — says no route produced it, and names none. Rendering a route for a
      cohort with no profiles would be inventing provenance for a measurement that does not
      exist.
    """
    routes = coverage.execution_routes
    if not routes:
        return (
            f"{PROVENANCE_LINE_PREFIX} none — this cohort contains no profiled adults, so "
            "no route produced it and no coverage number here is route-labelled."
        )
    parts: list[str] = []
    for route in routes:
        for (pair_route, backend), count in coverage.profiles_by_route_backend.items():
            if pair_route is not route:
                continue
            if backend == UNKNOWN_SEARCH_BACKEND:
                annotation = " (backend metadata missing)"
            elif backend not in KNOWN_SEARCH_BACKENDS:
                annotation = " (unrecognised backend)"
            else:
                annotation = ""
            parts.append(
                f"`{route.value}` · `{backend}` · {count} "
                f"{'profile' if count == 1 else 'profiles'}{annotation}"
            )
    panel = ""
    if coverage.panel_profiles:
        panel_parts = ", ".join(
            f"`{backend}` · {count} {'profile' if count == 1 else 'profiles'}"
            + (
                " (backend metadata missing)"
                if backend == UNKNOWN_SEARCH_BACKEND
                else " (unrecognised backend)"
                if backend not in KNOWN_SEARCH_BACKENDS
                else ""
            )
            for backend, count in coverage.panel_profiles_by_backend.items()
        )
        panel = f"; **panel:** {panel_parts}"
    if len(parts) == 1:
        return f"{PROVENANCE_LINE_PREFIX} {parts[0]}{panel}."
    if len(routes) == 1:
        return (
            f"{PROVENANCE_LINE_PREFIX} `{routes[0].value}` across {len(parts)} frozen "
            f"backend labels: {', '.join(parts)}{panel}."
        )
    return (
        f"{PROVENANCE_LINE_PREFIX} mixed — {coverage.profiles} profiled adults across "
        f"{len(routes)} routes: {', '.join(parts)}{panel}. The routes do not share a search backend in "
        "general, so the numbers below are not a measurement of any one of them."
    )


def coverage_report_markdown(
    coverage: EducationCoverage,
    *,
    cohort_label: str,
    excluded_profiles_note: str | None = None,
) -> str:
    """Render a measured coverage report (spec §5.2), deterministically.

    The lede states what the report is *not* before it states any number, for the same
    reason :func:`~mip_assembler.supporting_evidence.lede` does: a coverage table read
    without that sentence turns into a ranking of households by how much of their schooling
    the web happened to publish.

    ``excluded_profiles_note`` is the producer's statement of who this number does **not**
    cover (issue #320), rendered inside the lede rather than after the tables. A cohort can
    legitimately contain a profiled adult nobody researched, whose R1 verdict is absent, or
    whose run carries no frozen execution snapshot to be route-labelled from; every one of
    those is a gap in *our* coverage and none of them may be folded into ``not_found``. A
    caveat a reader reaches after the numbers is a caveat they reach after forming a view of
    them, so it goes above. Default ``None`` renders exactly the pre-#320 document, byte for
    byte.
    """
    total = coverage.profiles
    lines = [
        f"# Issue #256 education coverage — {cohort_label}",
        "",
        coverage_provenance_line(coverage),
        "",
        "Coverage is **route-bound** (ADR-0025 §7.2). This report measures how often "
        "research finds a subject's education, and the execution routes do not share a "
        "search backend — so the backend is not an implementation detail of the "
        "measurement, it is substantially the thing being measured. A number produced on "
        "one route is evidence about that route.",
        "",
        "Measured coverage of the education research target over one live cohort. Every "
        "number below is a statement about **what the public web published**, not about "
        "the people researched. A profile with no sourceable education is UNKNOWN; it is "
        "never a weaker profile, it lowers no score, and nothing in this report is an "
        "input to one (#256 Ground Rules 2 and 7; ADR-0022 §7).",
        "",
        "This report makes no recommendation about #261. It supplies the numbers #261's "
        "go/no-go reads.",
        "",
    ]
    if excluded_profiles_note is not None:
        lines.extend([excluded_profiles_note, ""])
    lines += [
        "## Coverage",
        "",
        "| Measure | Count |",
        "| :--- | ---: |",
        f"| Profiled adults in cohort | {total} |",
        f"| Households | {coverage.households} |",
        f"| Education records | {coverage.records} |",
        f"| Profiles with at least one record | {coverage.profiles_with_records} |",
        f"| Profiles with none | {coverage.profiles_with_no_records} |",
        f"| Distinct institutions named | {coverage.institutions_named} |",
        "",
        "## Dates",
        "",
        "| Basis | Records |",
        "| :--- | ---: |",
        f"| Stated attendance years | {coverage.stated_dates} |",
        f"| Estimated (projected, marked) | {coverage.estimated_dates} |",
        f"| No attendance years | {coverage.no_dates} |",
        "",
        "## Source type",
        "",
        "| Source | Records |",
        "| :--- | ---: |",
    ]
    lines.extend(
        f"| {bucket.replace('_', ' ')} | {coverage.by_source_bucket[bucket]} |"
        for bucket in REPORT_SOURCE_BUCKET_ORDER
    )
    lines.extend(
        [
            "",
            "## Identity-anchoring refusals",
            "",
            "Counted separately from *not found* on purpose: a refusal means a source named "
            "a school and could not tie it to this person, and adding the two together "
            "would overstate coverage and hide how often the rule is doing work (§5.2).",
            "",
            "| Measure | Count |",
            "| :--- | ---: |",
            f"| Targets refused under the anchoring rule | {coverage.identity_refusals} |",
            f"| Profiles whose only outcome was a refusal | "
            f"{coverage.profiles_refused_on_identity} |",
            "",
            "## Missingness by researchability",
            "",
            "Spec §5.1 predicts education coverage correlates with published-bio "
            "availability, which is the researchability bias #259 exists to measure. The "
            "cross-tab is reported raw so the cells are visible rather than a ratio.",
            "",
            "| R1 footprint | Has education | Profiles |",
            "| :--- | :--- | ---: |",
        ]
    )
    for researchable in (True, False):
        for has_education in (True, False):
            label = "substantial or thin" if researchable else "none_found or ambiguous"
            lines.append(
                f"| {label} | {'yes' if has_education else 'no'} | "
                f"{coverage.missingness_by_researchability[(researchable, has_education)]} |"
            )
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "EXECUTION_ROUTE_ORDER",
    "KNOWN_SEARCH_BACKENDS",
    "PROVENANCE_LINE_PREFIX",
    "REPORT_SOURCE_BUCKETS",
    "REPORT_SOURCE_BUCKET_ORDER",
    "RESEARCHABLE_VERDICTS",
    "UNKNOWN_SEARCH_BACKEND",
    "EducationCoverage",
    "EducationOutcome",
    "ExecutionRoute",
    "ProfileEducationOutcome",
    "anchor_matches_profile",
    "attendance_phrase",
    "coverage_provenance_line",
    "coverage_report_markdown",
    "degree_phrase",
    "education_coverage",
    "education_details",
    "education_records",
    "execution_route_of",
    "institutions",
    "panel_search_backend_label",
    "profile_attachment_refusal",
    "search_backend_label",
]
