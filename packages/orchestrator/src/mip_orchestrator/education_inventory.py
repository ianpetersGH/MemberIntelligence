"""A read-only inventory of the education evidence already on the roster (issue #261 S1).

This module counts. It does not research, does not enrich, and writes nothing — the live
gap-filling run is #261 S3, and it is a separate, explicitly-not-a-closure-blocker slice.
What #261's go/no-go needs first is a plain answer to "what does the store already hold",
and until now there was no producer that could give one: :mod:`education_coverage` (#320)
measures a *finished cohort's* route-bound outcome, which is a narrower question than "walk
the whole roster and say what is there, regardless of whether a route was ever frozen for
it."

D23 (#616) changed what a "schooling" record can be: the structured payload used to accept
college-level study only, and now accepts primary or secondary schooling too, provided a
source anchors it to the profile. This inventory does not assume college-only either — it
reads :class:`~mip_contracts.education.EducationRecordSubtype` off the stored record rather
than filtering to a fixed subset, so a secondary- or primary-school record counts exactly
like an undergraduate one.

Three fields carry the same wrong-answer traps :mod:`education_coverage` names, and this
module resolves them the same way rather than re-deriving a looser rule for a "just
counting" report:

* **A profile's own records, never the household's** (ADR-0023 §5). ``person_id`` is
  filtered before anything is counted.
* **A household-attached identity refusal names no person** — because giving it one would
  accept the schooling onto the profile the sources did not tie it to (§3.2 anchoring
  rule, #321). It is counted against the profile whose *run* produced it, via
  :func:`~mip_orchestrator.education_coverage._identity_refusals_by_run`, reused rather
  than re-implemented so the two reports can never disagree about what a refusal is.
* **A route or backend is read from the R2 run's stamped provenance, or recorded as
  absent.** Never re-derived from today's configuration or the environment (#304,
  ADR-0025 §7.2). Unlike :mod:`education_coverage`, a profile with no snapshot is not
  *excluded* here — there is no coverage number this report has to keep honest by
  exclusion. This report has no denominator to protect; it has a roster to describe.

No claim text, no institution name, and no display name is retained anywhere in the output.
The inventory counts what is recorded; it never reproduces it. A byte-stable JSON rendering
therefore contains only ids, enums, and counts — nothing a later reader could mistake for a
sourced value.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from mip_contracts.education import EducationRecordDetail, EducationRecordSubtype
from mip_contracts.enums import CallSite, ClaimCategory, FootprintVerdict
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.ids import HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import PersonProfile, ProfileResearchPosture, ProfileSupersession
from mip_contracts.research import ResearchRunRecord
from mip_contracts.research_anchor import ResearchAnchor

from .education_coverage import IDENTITY_REFUSAL_REASON, _identity_refusals_by_run

#: The environment variables AGENT-PROTOCOL §4 identifies as the live-database trap. A DSN
#: must be supplied inline on the ``--dsn`` flag; this report refuses to start if any of
#: these is exported into the shell, because the store harness these names point at can
#: reset a schema, and this has previously wiped a live database.
LIVE_DSN_ENV_VARS: tuple[str, ...] = ("MIP_PG_DSN", "MIP_DATABASE_URL", "DATABASE_URL")


class LiveDsnInEnvironment(RuntimeError):
    """Raised when a live-database environment variable is exported (AGENT-PROTOCOL §4)."""


def refuse_live_dsn_in_environment(override: dict[str, str] | None = None) -> None:
    """Refuse to proceed if a live DSN is exported into the environment.

    Called before anything else opens a store. A DSN belongs inline on the one command that
    needs it; an exported one is how a read-only inventory run turns into the shell a later
    ``pytest`` invocation resets a live schema in.

    Each name is read through its own literal lookup rather than a loop over
    :data:`LIVE_DSN_ENV_VARS` — ``test_environment_allowlist.py`` (Phase 4 §7.2 V5)
    statically greps production code for every environment key it reads (by exact literal
    argument, and by the exact parameter name ``env``/``environ`` a ``.get`` call is made
    on), and a dynamic lookup — or a parameter merely *named* like the real environment —
    would hide this module's key set from that audit instead of declaring it. ``override``
    is a plain test seam and is never called ``env``, so it never collides with that scan.
    """
    if override is not None:
        present = [
            name
            for name in ("MIP_PG_DSN", "MIP_DATABASE_URL", "DATABASE_URL")
            if override.get(name)
        ]
    else:
        present = [
            name
            for name, value in (
                ("MIP_PG_DSN", os.getenv("MIP_PG_DSN")),
                ("MIP_DATABASE_URL", os.getenv("MIP_DATABASE_URL")),
                ("DATABASE_URL", os.getenv("DATABASE_URL")),
            )
            if value
        ]
    if present:
        raise LiveDsnInEnvironment(
            "refusing to start: "
            + ", ".join(present)
            + " is set in the environment. A DSN must be supplied inline on the command "
            "(e.g. --dsn), never exported — an exported live DSN is the trap that has "
            "previously reset a live database out from under a test run (AGENT-PROTOCOL §4)."
        )


@runtime_checkable
class MemberEducationInventoryStore(Protocol):
    """The complete read surface this inventory is allowed to touch. No writer.

    The same discipline :mod:`education_coverage`'s ``EducationCoverageStore`` uses: every
    function in this module is typed against this protocol alone, so ``mypy`` rejects a call
    to any store method that could write. It extends that six-read protocol's shape with
    three more reads — ``list_households`` (this report's own cohort is "the whole roster",
    not an operator-named list), ``get_run`` and ``research_anchors_for_profile`` (declared
    for the same reason ``EducationCoverageStore`` is imported rather than copied: #261 S2
    and S4 consume this module's contract and may need the fuller surface even where S1's
    own producer does not exercise every read on it).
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

    def research_anchors_for_profile(self, profile_id: ProfileId) -> tuple[ResearchAnchor, ...]: ...


def _live_profiles(
    store: MemberEducationInventoryStore, household: HouseholdId
) -> tuple[PersonProfile, ...]:
    """The household's profiled adults a repair has not retired (ADR-0024 §1/§2).

    Identical filter to ``education_coverage._live_profiles``: ``person_profile`` is
    append-only, so a repair retires a profile without removing it, and counting the
    tombstoned row would double-count one person and inflate the roster.
    """
    superseded = {row.superseded_profile_id for row in store.supersessions_for_household(household)}
    return tuple(
        profile
        for profile in store.profiles_for_household(household)
        if profile.profile_id not in superseded
    )


@dataclass(frozen=True)
class ProfileEducationInventory:
    """What is currently recorded for one live profiled adult. Counts and enums only."""

    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    posture: ProfileResearchPosture
    footprint: FootprintVerdict | None
    payload_records: int
    category_only_records: int
    identity_refusals: int
    latest_r2_prompt_version: str | None
    latest_r2_completed_at: datetime | None
    latest_r2_gateway: str | None
    latest_r2_search_engine: str | None
    latest_r2_has_snapshot: bool
    subtypes_present: tuple[EducationRecordSubtype, ...]

    def to_json(self) -> dict[str, object]:
        return {
            "household_id": str(self.household_id),
            "person_id": str(self.person_id),
            "profile_id": str(self.profile_id),
            "posture": self.posture.value,
            "footprint": self.footprint.value if self.footprint is not None else None,
            "payload_records": self.payload_records,
            "category_only_records": self.category_only_records,
            "identity_refusals": self.identity_refusals,
            "latest_r2_prompt_version": self.latest_r2_prompt_version,
            "latest_r2_completed_at": (
                self.latest_r2_completed_at.isoformat()
                if self.latest_r2_completed_at is not None
                else None
            ),
            "latest_r2_gateway": self.latest_r2_gateway,
            "latest_r2_search_engine": self.latest_r2_search_engine,
            "latest_r2_has_snapshot": self.latest_r2_has_snapshot,
            "subtypes_present": [subtype.value for subtype in self.subtypes_present],
        }


@dataclass(frozen=True)
class PostureAndPayloadCount:
    """How many live profiled adults share one posture and one has-payload state."""

    posture: str
    has_payload: bool
    count: int

    def to_json(self) -> dict[str, object]:
        return {"posture": self.posture, "has_payload": self.has_payload, "count": self.count}


@dataclass(frozen=True)
class PromptVersionCount:
    """How many live profiled adults' latest R2 run carried one prompt version."""

    prompt_version: str | None
    count: int

    def to_json(self) -> dict[str, object]:
        return {"prompt_version": self.prompt_version, "count": self.count}


@dataclass(frozen=True)
class GatewayCount:
    """How many live profiled adults' latest R2 run carried one gateway (execution route)."""

    gateway: str | None
    count: int

    def to_json(self) -> dict[str, object]:
        return {"gateway": self.gateway, "count": self.count}


@dataclass(frozen=True)
class MemberEducationInventory:
    """The whole roster's education-evidence inventory, as of one moment.

    Aggregates are recomputed properties over ``profiles`` rather than accumulated during
    the walk, so there is exactly one place counting can disagree with itself.
    """

    as_of: datetime
    cohort_label: str
    profiles: tuple[ProfileEducationInventory, ...]

    @property
    def profiles_considered(self) -> int:
        return len(self.profiles)

    @property
    def snapshot_count(self) -> int:
        return sum(1 for row in self.profiles if row.latest_r2_has_snapshot)

    @property
    def payload_profile_count(self) -> int:
        return sum(1 for row in self.profiles if row.payload_records > 0)

    @property
    def by_posture_and_payload(self) -> tuple[PostureAndPayloadCount, ...]:
        """Profile counts, grouped by posture and whether any payload record exists."""
        counts: dict[tuple[str, bool], int] = {}
        for row in self.profiles:
            key = (row.posture.value, row.payload_records > 0)
            counts[key] = counts.get(key, 0) + 1
        return tuple(
            PostureAndPayloadCount(posture=posture, has_payload=has_payload, count=count)
            for (posture, has_payload), count in sorted(counts.items())
        )

    @property
    def by_prompt_version(self) -> tuple[PromptVersionCount, ...]:
        """Profile counts, grouped by the prompt version their latest R2 run carried."""
        counts: dict[str | None, int] = {}
        for row in self.profiles:
            counts[row.latest_r2_prompt_version] = counts.get(row.latest_r2_prompt_version, 0) + 1
        return tuple(
            PromptVersionCount(prompt_version=version, count=count)
            for version, count in sorted(
                counts.items(), key=lambda item: (item[0] is None, item[0] or "")
            )
        )

    @property
    def by_gateway(self) -> tuple[GatewayCount, ...]:
        """Profile counts, grouped by the gateway their latest R2 run recorded."""
        counts: dict[str | None, int] = {}
        for row in self.profiles:
            label = row.latest_r2_gateway
            counts[label] = counts.get(label, 0) + 1
        return tuple(
            GatewayCount(gateway=gateway, count=count)
            for gateway, count in sorted(
                counts.items(), key=lambda item: (item[0] is None, item[0] or "")
            )
        )

    def to_json(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "cohort_label": self.cohort_label,
            "profiles_considered": self.profiles_considered,
            "snapshot_count": self.snapshot_count,
            "payload_profile_count": self.payload_profile_count,
            "by_posture_and_payload": [row.to_json() for row in self.by_posture_and_payload],
            "by_prompt_version": [row.to_json() for row in self.by_prompt_version],
            "by_gateway": [row.to_json() for row in self.by_gateway],
            "profiles": [row.to_json() for row in self.profiles],
        }

    def to_json_bytes(self) -> bytes:
        """Byte-stable rendering: sorted keys, fixed separators, one trailing newline."""
        return (json.dumps(self.to_json(), sort_keys=True, indent=2) + "\n").encode("utf-8")


def _subtypes_present(records: Sequence[EvidenceRecord]) -> tuple[EducationRecordSubtype, ...]:
    """The distinct education subtypes named by this profile's own payload records.

    Read from the enum on each record's own detail, never assumed to be college-level:
    D23 (#616) means a ``secondary_school`` or ``primary_school`` record is exactly as
    countable here as an ``undergraduate_study`` one.
    """
    seen: set[EducationRecordSubtype] = set()
    for record in records:
        if isinstance(record.detail, EducationRecordDetail):
            seen.add(record.detail.subtype)
    return tuple(sorted(seen, key=lambda subtype: subtype.value))


def _inventory_profile(
    store: MemberEducationInventoryStore,
    household: HouseholdId,
    profile: PersonProfile,
    education_records: Sequence[EvidenceRecord],
    refusals_by_run: dict[RunId, int],
) -> ProfileEducationInventory:
    own_records = tuple(
        record for record in education_records if record.person_id == profile.person_id
    )
    payload_records = tuple(record for record in own_records if record.detail is not None)
    category_only_records = tuple(
        record
        for record in own_records
        if record.detail is None and record.attachment_reason != IDENTITY_REFUSAL_REASON
    )

    triage_run = store.latest_profile_run(profile.profile_id, CallSite.R1)
    # ``None`` here means "no such run has been made", never "no footprint" — the same
    # non-default education_coverage.py applies, for the same reason.
    footprint = triage_run.footprint_verdict if triage_run is not None else None

    deep_run = store.latest_profile_run(profile.profile_id, CallSite.R2)
    if deep_run is None:
        prompt_version: str | None = None
        completed_at: datetime | None = None
        gateway: str | None = None
        search_engine: str | None = None
        has_snapshot = False
        identity_refusals = 0
    else:
        prompt_version = deep_run.prompt_version
        completed_at = deep_run.completed_at
        # These are provenance stamped by the R2 run. Ordinary bootstrap/research runs
        # have no EvaluationRun snapshot, so reading a snapshot here would erase the
        # gateway/search-engine evidence this inventory is meant to report.
        gateway = deep_run.gateway
        search_engine = deep_run.search_engine
        has_snapshot = deep_run.evaluation_run_id is not None
        identity_refusals = refusals_by_run.get(deep_run.run_id, 0)

    return ProfileEducationInventory(
        household_id=household,
        person_id=profile.person_id,
        profile_id=profile.profile_id,
        posture=profile.research_posture,
        footprint=footprint,
        payload_records=len(payload_records),
        category_only_records=len(category_only_records),
        identity_refusals=identity_refusals,
        latest_r2_prompt_version=prompt_version,
        latest_r2_completed_at=completed_at,
        latest_r2_gateway=gateway,
        latest_r2_search_engine=search_engine,
        latest_r2_has_snapshot=has_snapshot,
        subtypes_present=_subtypes_present(payload_records),
    )


def inventory_member_education(
    store: MemberEducationInventoryStore,
    *,
    households: Sequence[HouseholdId] | None = None,
    as_of: datetime,
    cohort_label: str = "whole roster",
) -> MemberEducationInventory:
    """Walk the roster (or the named households) and count what education evidence exists.

    Read-only by construction, in the same three ways :mod:`education_coverage` and
    :mod:`identity_dry_run` assert it: every function here is typed against
    :class:`MemberEducationInventoryStore`, a protocol with no writer; the CLI hands it a
    store whose writers it never names; and the test suite asserts the store is unchanged
    afterwards.

    ``households=None`` inventories every household :meth:`MemberEducationInventoryStore.
    list_households` returns — the default cohort for a report whose whole point is "what
    does the roster currently hold", not an operator-selected subset.
    """
    named = list(store.list_households()) if households is None else list(households)
    rows: list[ProfileEducationInventory] = []
    for household in named:
        education_records = store.evidence_records_for(household, category=ClaimCategory.education)
        refusals_by_run = _identity_refusals_by_run(education_records)
        rows.extend(
            _inventory_profile(store, household, profile, education_records, refusals_by_run)
            for profile in _live_profiles(store, household)
        )
    return MemberEducationInventory(as_of=as_of, cohort_label=cohort_label, profiles=tuple(rows))


def inventory_markdown(
    inventory: MemberEducationInventory, *, configured_prompt_version: str
) -> str:
    """The whole document. States coverage as observed, never as hoped.

    The first paragraph is required (by #261 S1's "Done when") to name the prompt version
    ``config.yaml`` pins at the time this ran, the count of R2 runs with/without a snapshot,
    and whether any payload rows exist at all — before any table, exactly the same "state
    what is not covered before any number" discipline ``education_coverage``'s report uses.
    """
    payload_exists = inventory.payload_profile_count > 0
    with_snapshot = inventory.snapshot_count
    without_snapshot = inventory.profiles_considered - inventory.snapshot_count
    prompt_versions = sorted(
        {row.prompt_version for row in inventory.by_prompt_version if row.prompt_version}
    )
    prompt_version_text = (
        ", ".join(f"`{v}`" for v in prompt_versions) if prompt_versions else "none recorded"
    )

    lines = [
        f"# Member education inventory — {inventory.cohort_label}",
        "",
        f"**As of:** {inventory.as_of.isoformat()}",
        "",
        f"The configured research prompt version is `{configured_prompt_version}`. "
        f"Prompt version(s) recorded on a live R2 run at this moment: {prompt_version_text}. "
        f"{with_snapshot} of {inventory.profiles_considered} live profiled adults' latest R2 "
        f"run carries a frozen evaluation snapshot; {without_snapshot} do not. "
        + (
            "At least one payload education record exists on the roster."
            if payload_exists
            else "**No payload education record exists on the roster at all** — every "
            "education-category evidence record currently stored is category-only or an "
            "identity refusal."
        ),
        "",
        "This is a read-only inventory of what is currently recorded. It is not a measured "
        "coverage number (that is `mip education-coverage`, issue #320) and it does not "
        "research, enrich, or write anything — the live gap-filling run is issue #261 S3, "
        "and it is explicitly not a closure blocker for this slice.",
        "",
        "## Roster totals",
        "",
        f"- Live profiled adults considered: {inventory.profiles_considered}",
        f"- Profiles with at least one payload education record: {inventory.payload_profile_count}",
        f"- Profiles with an R2 snapshot on their latest run: {inventory.snapshot_count}",
        "",
        "## By posture × has-payload",
        "",
        "| Posture | Has payload | Profiles |",
        "| :--- | :--- | ---: |",
    ]
    lines.extend(
        f"| `{row.posture}` | {row.has_payload} | {row.count} |"
        for row in inventory.by_posture_and_payload
    )
    lines.extend(
        [
            "",
            "## By latest-R2 prompt version",
            "",
            "| Prompt version | Profiles |",
            "| :--- | ---: |",
        ]
    )
    lines.extend(
        f"| {'`' + row.prompt_version + '`' if row.prompt_version else '_none (no R2 run)_'} "
        f"| {row.count} |"
        for row in inventory.by_prompt_version
    )
    lines.extend(["", "## By latest-R2 gateway", "", "| Gateway | Profiles |", "| :--- | ---: |"])
    lines.extend(
        f"| {'`' + row.gateway + '`' if row.gateway else '_none recorded_'} | {row.count} |"
        for row in inventory.by_gateway
    )
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "LIVE_DSN_ENV_VARS",
    "GatewayCount",
    "LiveDsnInEnvironment",
    "MemberEducationInventory",
    "MemberEducationInventoryStore",
    "PostureAndPayloadCount",
    "ProfileEducationInventory",
    "PromptVersionCount",
    "inventory_markdown",
    "inventory_member_education",
    "refuse_live_dsn_in_environment",
]
