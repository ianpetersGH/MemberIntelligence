"""Issue #257 §S7 — alias candidate derivation and application.

``derive_alias_candidates`` only *proposes*: two organization spellings on one source page,
for one person, describing intervals that do not conflict. ``apply_alias_candidates`` is the
gate that decides which proposals become a store row — refusing a candidate with no evidence,
a candidate that conflicts with another over one alias's canonical, and a candidate whose
canonical is itself proposed as someone else's alias (a chain). The four behaviours the S7
spec requires are each their own test below.

S4 provides the real durable `append_organization_alias` store surface. This file exercises
:func:`apply_alias_candidates` against ``_FixtureAliasStore``, a minimal double that
implements the same idempotent append contract :func:`mip_contracts.evidence.append_evidence_record`
already uses elsewhere in this store family (same content twice is a no-op; conflicting content
under the same key is refused).
"""

from __future__ import annotations

import json
from datetime import date
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from mip_contracts.affiliation import AffiliationOrganizationKind
from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceSubjectAttribution,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.roles import DateBasis, DatePrecision, RoleRecordSubtype, role_detail
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.affiliation_aliases import (
    AliasApplyReport,
    AliasCandidate,
    AppliedAlias,
    apply_alias_candidates,
    derive_alias_candidates,
)
from mip_orchestrator.cli import main

HH = HouseholdId("hh-257-alias")
HH_OTHER = HouseholdId("hh-257-alias-other")
PERSON = PersonId("person-257-alias")
PERSON_OTHER = PersonId("person-257-alias-other")
RUN = RunId("run-257-alias")


class _FixtureAliasStore:
    """A minimal double for the S4 `OrganizationAliasStore` surface (unbuilt).

    Keyed by ``alias_key`` alone, mirroring `append_evidence_record`'s own
    same-content-is-a-no-op, different-content-is-refused contract.
    """

    def __init__(self) -> None:
        self._rows: dict[str, AppliedAlias] = {}

    def append_organization_alias(
        self,
        *,
        alias_key: str,
        canonical_key: str,
        organization_kind: AffiliationOrganizationKind,
        basis: str,
        source_refs: tuple[str, ...],
        decision_ref: str | None = None,
    ) -> AppliedAlias:
        existing = self._rows.get(alias_key)
        candidate = AppliedAlias(
            alias_key=alias_key,
            canonical_key=canonical_key,
            organization_kind=organization_kind,
            basis=basis,
            source_refs=source_refs,
            decision_ref=decision_ref,
            created=True,
        )
        if existing is not None:
            if (
                existing.canonical_key == candidate.canonical_key
                and existing.organization_kind == candidate.organization_kind
                and existing.basis == candidate.basis
                and existing.source_refs == candidate.source_refs
                and existing.decision_ref == candidate.decision_ref
            ):
                return existing.model_copy(update={"created": False})
            raise ValueError(
                f"alias {alias_key!r} already recorded with a different canonical/basis"
            )
        self._rows[alias_key] = candidate
        return candidate


def _record(
    *,
    claim_id: str,
    organization_name: str,
    source_url: str,
    household: HouseholdId = HH,
    person: PersonId | None = PERSON,
    start_date: date | None = None,
    end_date: date | None = None,
    underlying_event_key: str | None = None,
) -> EvidenceRecord:
    detail = role_detail(
        subtype=RoleRecordSubtype.employment,
        organization_name=organization_name,
        start_date=start_date,
        end_date=end_date,
        start_precision=DatePrecision.year if start_date else DatePrecision.unknown,
        end_precision=DatePrecision.year if end_date else DatePrecision.unknown,
        date_basis=DateBasis.stated,
    )
    record = new_evidence_record(
        household_id=household,
        run_id=RUN,
        claim_id=ClaimId(f"{RUN}-{claim_id}"),
        category=ClaimCategory.affiliation,
        claim=f"Works at {organization_name}",
        source_url=source_url,
        source_date=date(2026, 1, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason="no_open_slot_for_category",
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        person_id=person,
        detail=detail,
        effective_from=start_date,
        effective_to=end_date,
    )
    if underlying_event_key is not None:
        record = record.model_copy(update={"underlying_event_key": underlying_event_key})
    return record


# ---------------------------------------------------------------------------
# derive_alias_candidates
# ---------------------------------------------------------------------------


def test_one_page_two_spellings_for_one_person_becomes_a_candidate() -> None:
    records = [
        _record(claim_id="a", organization_name="IBM", source_url="https://x/bio"),
        _record(
            claim_id="b",
            organization_name="International Business Machines",
            source_url="https://x/bio",
        ),
        # A third mention of the more common spelling elsewhere breaks the frequency tie.
        _record(
            claim_id="c",
            organization_name="International Business Machines",
            source_url="https://x/other",
        ),
    ]
    candidates = derive_alias_candidates(records)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.canonical_key == "international-business-machines"
    assert candidate.alias_key == "ibm"
    assert len(candidate.source_refs) == 2
    assert candidate.organization_kind == "employer"


def test_two_different_organizations_for_one_person_on_one_page_are_not_merged() -> None:
    """The central risk: a page naming a prior and a current employer must never become an
    alias candidate just because it names two spellings on one page — here the two roles
    have non-overlapping stated intervals, which is the ordinary "was at X, now at Y" case."""
    records = [
        _record(
            claim_id="a",
            organization_name="Acme Corp",
            source_url="https://x/bio",
            start_date=date(2010, 1, 1),
            end_date=date(2015, 1, 1),
        ),
        _record(
            claim_id="b",
            organization_name="Beta Industries",
            source_url="https://x/bio",
            start_date=date(2016, 1, 1),
            end_date=None,
        ),
    ]
    assert derive_alias_candidates(records) == []


def test_two_spellings_for_different_people_on_the_same_page_are_not_merged() -> None:
    """A household bio page naming two different members' two different employers must not
    fold into an alias just because it is one page."""
    records = [
        _record(claim_id="a", organization_name="Acme Corp", source_url="https://x/bio"),
        _record(
            claim_id="b",
            organization_name="Beta Industries",
            source_url="https://x/bio",
            person=PERSON_OTHER,
        ),
    ]
    assert derive_alias_candidates(records) == []


def test_shared_underlying_event_key_is_a_candidate_even_without_stated_dates() -> None:
    records = [
        _record(
            claim_id="a",
            organization_name="IBM",
            source_url="https://x/bio",
            underlying_event_key="event-257-1",
        ),
        _record(
            claim_id="b",
            organization_name="International Business Machines",
            source_url="https://x/bio",
            underlying_event_key="event-257-1",
        ),
    ]
    candidates = derive_alias_candidates(records)
    assert len(candidates) == 1
    assert {candidates[0].alias_key, candidates[0].canonical_key} == {
        "ibm",
        "international-business-machines",
    }


def test_distinct_or_missing_underlying_event_keys_never_fall_back_to_undated_match() -> None:
    """Different event keys are distinct underlying events, not a reason to merge names."""
    records = [
        _record(
            claim_id="a",
            organization_name="Acme Corp",
            source_url="https://x/bio",
            underlying_event_key="event-257-a",
        ),
        _record(
            claim_id="b",
            organization_name="Acme Holdings",
            source_url="https://x/bio",
            underlying_event_key="event-257-b",
        ),
    ]
    assert derive_alias_candidates(records) == []


def test_personless_records_are_not_an_alias_source() -> None:
    records = [
        _record(
            claim_id="a",
            organization_name="Acme Corp",
            source_url="https://x/bio",
            person=None,
        ),
        _record(
            claim_id="b",
            organization_name="Acme Holdings",
            source_url="https://x/bio",
            person=None,
        ),
    ]
    assert derive_alias_candidates(records) == []


# ---------------------------------------------------------------------------
# apply_alias_candidates — the four required behaviours
# ---------------------------------------------------------------------------


def test_a_candidate_with_no_source_refs_is_refused() -> None:
    store = _FixtureAliasStore()
    candidate = AliasCandidate(
        alias_key="acme corp", canonical_key="acme corporation", organization_kind="employer"
    )
    report = apply_alias_candidates(store, [candidate], basis="same_source_page")
    assert report.applied == ()
    assert len(report.missing_evidence) == 1
    assert "no source_refs" in report.missing_evidence[0]
    assert store._rows == {}


def test_two_candidates_mapping_one_alias_to_two_canonicals_conflict_and_neither_applies() -> None:
    store = _FixtureAliasStore()
    candidates = [
        AliasCandidate(
            alias_key="acme",
            canonical_key="acme corporation",
            organization_kind="employer",
            source_refs=("evidence-a",),
        ),
        AliasCandidate(
            alias_key="acme",
            canonical_key="acme holdings",
            organization_kind="employer",
            source_refs=("evidence-b",),
        ),
    ]
    report = apply_alias_candidates(store, candidates, basis="same_source_page")
    assert report.applied == ()
    assert len(report.conflicts) == 1
    assert "alias_conflict" in report.conflicts[0]
    assert "acme" not in store._rows


def test_applying_the_same_candidate_twice_is_idempotent() -> None:
    store = _FixtureAliasStore()
    candidate = AliasCandidate(
        alias_key="acme corp",
        canonical_key="acme corporation",
        organization_kind="employer",
        source_refs=("evidence-a", "evidence-b"),
    )
    first = apply_alias_candidates(store, [candidate], basis="same_source_page")
    second = apply_alias_candidates(store, [candidate], basis="same_source_page")

    assert len(first.applied) == 1 and first.applied[0].created is True
    assert len(second.applied) == 1 and second.applied[0].created is False
    assert first.applied[0].model_copy(update={"created": True}) == second.applied[0].model_copy(
        update={"created": True}
    )
    assert len(store._rows) == 1


def test_a_canonical_that_is_itself_a_proposed_alias_is_refused_no_chains() -> None:
    store = _FixtureAliasStore()
    candidates = [
        AliasCandidate(
            alias_key="acme",
            canonical_key="acme corp",
            organization_kind="employer",
            source_refs=("evidence-a",),
        ),
        AliasCandidate(
            alias_key="acme corp",
            canonical_key="acme corporation",
            organization_kind="employer",
            source_refs=("evidence-b",),
        ),
    ]
    report = apply_alias_candidates(store, candidates, basis="same_source_page")
    # acme -> acme corp is refused as a chain because acme corp is itself an alias here;
    # acme corp -> acme corporation has no such conflict and applies clean.
    assert len(report.chains) == 1
    assert "alias_chain" in report.chains[0]
    applied_aliases = {row.alias_key for row in report.applied}
    assert applied_aliases == {"acme corp"}
    assert "acme" not in store._rows


def test_operator_basis_without_a_decision_ref_is_refused_by_the_apply_function() -> None:
    store = _FixtureAliasStore()
    candidate = AliasCandidate(
        alias_key="acme corp",
        canonical_key="acme corporation",
        organization_kind="employer",
        source_refs=("evidence-a",),
    )
    with pytest.raises(ValueError, match="decision-ref"):
        apply_alias_candidates(store, [candidate], basis="operator")


def test_alias_candidate_refuses_to_be_its_own_canonical() -> None:
    with pytest.raises(ValueError):
        AliasCandidate(alias_key="acme", canonical_key="acme", organization_kind="employer")


def test_empty_batch_reports_cleanly() -> None:
    store = _FixtureAliasStore()
    report = apply_alias_candidates(store, [], basis="same_source_page")
    assert report == AliasApplyReport()


def test_alias_apply_guard_is_reached_through_the_root_cli(tmp_path: Path, monkeypatch) -> None:
    """The production parser calls the concrete S4 store, not only a fixture double."""
    candidate_file = tmp_path / "aliases.json"
    candidate_file.write_text(
        json.dumps(
            [
                {
                    "alias_key": "acme corp",
                    "canonical_key": "acme corporation",
                    "organization_kind": "employer",
                    "source_refs": ["evidence-a"],
                }
            ]
        ),
        encoding="utf-8",
    )
    store = InMemoryStore()
    monkeypatch.setattr(
        "mip_orchestrator.cli.affiliation.build_foundation",
        lambda **_kwargs: SimpleNamespace(store=store),
    )
    out = StringIO()
    assert main(["affiliation", "alias", "apply", str(candidate_file)], out=out) == 0
    assert "applied           1" in out.getvalue()
    assert "created" in out.getvalue()
    (alias,) = store.organization_aliases()
    assert alias.alias_key == "acme corp"
