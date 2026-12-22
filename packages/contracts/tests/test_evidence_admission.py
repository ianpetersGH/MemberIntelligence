"""Issue #617 S4 — the unified, route-neutral evidence-admission decision contract.

The tests that matter here are the ones that fail if admission ever becomes a property of
the pipe rather than of the claim: the route-neutrality signature and import tests, and the
every-route-decides-identically test. The rest pin the layer semantics #618, #430 and #93
build on.
"""

from __future__ import annotations

import ast
import inspect
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from mip_contracts import evidence_admission
from mip_contracts.enums import NON_SLOT_CLAIM_CATEGORIES, CallSite, ClaimCategory, DateStatus
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.evidence_admission import (
    ADMISSION_STANDARD_V1,
    CHECK_CATEGORY_RESOLVES,
    CHECK_CITATION_PRESENT,
    CHECK_CLAIM_NAMES_SUBJECT,
    CHECK_DATE_RECORDED,
    CHECK_FEATURE_LAYER_OPEN,
    CHECK_IDENTITY_CONFIRMED,
    CHECK_ROUTE_RECORDED,
    LAYER_REQUIRED_GROUPS,
    NOTE_UNDATED_EXPLICIT,
    REASON_ADMITTED,
    REASON_EVALUATION_ONLY,
    REASON_FEATURE_LAYER_NOT_OPEN,
    AdmissionCheck,
    AdmissionCheckGroup,
    AdmissionStandard,
    EvidenceAdmissionDecision,
    EvidenceAdmissionRequest,
    EvidenceLayer,
    decide,
)
from mip_contracts.slots import DEFAULT_CATEGORY_TO_SLOTS


def _admissible(**overrides: object) -> EvidenceAdmissionRequest:
    """A request that passes every open check, before ``overrides``."""

    fields: dict[str, object] = {
        "requested_layer": EvidenceLayer.accepted_evidence,
        "identity_confirmed": True,
        "subject_attribution": EvidenceSubjectAttribution.primary_person,
        "category": ClaimCategory.career,
        "citation_url": "https://example.org/press/appointment",
        "source_date": date(2025, 4, 2),
        "date_status": DateStatus.dated,
        "route_recorded": True,
    }
    fields.update(overrides)
    return EvidenceAdmissionRequest(**fields)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------
# Route neutrality
# ----------------------------------------------------------------------------------------


def test_decide_signature_accepts_no_call_site_or_provider() -> None:
    parameters = inspect.signature(decide).parameters
    assert set(parameters) == {"request", "standard"}
    for forbidden in ("call_site", "provider_name", "provider", "route", "model"):
        assert forbidden not in parameters


def test_admission_module_imports_no_call_site() -> None:
    source = Path(inspect.getsourcefile(evidence_admission) or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
    assert "CallSite" not in imported
    assert not hasattr(evidence_admission, "CallSite")


def test_request_refuses_a_route_carried_as_an_unknown_field() -> None:
    for forbidden in ("call_site", "provider_name"):
        with pytest.raises(ValidationError):
            _admissible(**{forbidden: CallSite.R1.value})


def test_the_same_claim_decides_identically_on_every_route() -> None:
    """A route is recorded, never asked about: all five call sites give one decision."""

    decisions = set()
    for call_site in CallSite:
        assert call_site.value  # the route exists and is recorded upstream
        decisions.add(decide(_admissible(route_recorded=True)))
    assert len(decisions) == 1
    only = decisions.pop()
    assert only.layer is EvidenceLayer.accepted_evidence
    assert only.reason == REASON_ADMITTED


# ----------------------------------------------------------------------------------------
# Layer semantics
# ----------------------------------------------------------------------------------------


def test_admitted_claim_reaches_accepted_evidence_with_no_failed_checks() -> None:
    decision = decide(_admissible())
    assert decision.layer is EvidenceLayer.accepted_evidence
    assert decision.checks_failed == ()
    assert decision.standard_version == ADMISSION_STANDARD_V1.version
    assert set(decision.checks_passed) == {
        CHECK_IDENTITY_CONFIRMED,
        CHECK_CLAIM_NAMES_SUBJECT,
        CHECK_CITATION_PRESENT,
        CHECK_DATE_RECORDED,
        CHECK_CATEGORY_RESOLVES,
        CHECK_ROUTE_RECORDED,
    }


def test_unconfirmed_identity_stays_an_evaluation_record() -> None:
    decision = decide(_admissible(identity_confirmed=False))
    assert decision.layer is EvidenceLayer.evaluation_record
    assert decision.reason == REASON_EVALUATION_ONLY
    assert decision.checks_failed == (CHECK_IDENTITY_CONFIRMED,)


@pytest.mark.parametrize(
    "attribution",
    [
        EvidenceSubjectAttribution.spouse,
        EvidenceSubjectAttribution.parent,
        EvidenceSubjectAttribution.adult_child,
        EvidenceSubjectAttribution.firm,
        EvidenceSubjectAttribution.fund,
        EvidenceSubjectAttribution.foundation,
        EvidenceSubjectAttribution.other,
    ],
)
def test_a_claim_naming_a_relative_or_entity_is_denied_for_the_subject(
    attribution: EvidenceSubjectAttribution,
) -> None:
    decision = decide(_admissible(subject_attribution=attribution))
    assert decision.layer is EvidenceLayer.evaluation_record
    assert CHECK_CLAIM_NAMES_SUBJECT in decision.checks_failed


@pytest.mark.parametrize(
    "attribution",
    [EvidenceSubjectAttribution.primary_person, EvidenceSubjectAttribution.household],
)
def test_subject_and_household_attribution_still_admit(
    attribution: EvidenceSubjectAttribution,
) -> None:
    decision = decide(_admissible(subject_attribution=attribution))
    assert decision.layer is EvidenceLayer.accepted_evidence


@pytest.mark.parametrize("citation", [None, "", "   "])
def test_missing_citation_is_denied(citation: str | None) -> None:
    decision = decide(_admissible(citation_url=citation))
    assert decision.layer is EvidenceLayer.evaluation_record
    assert CHECK_CITATION_PRESENT in decision.checks_failed


def test_explicitly_undated_claim_is_admitted_with_a_note() -> None:
    decision = decide(_admissible(source_date=None, date_status=DateStatus.undated))
    assert decision.layer is EvidenceLayer.accepted_evidence
    assert CHECK_DATE_RECORDED in decision.checks_passed
    assert decision.notes == (NOTE_UNDATED_EXPLICIT,)


def test_a_claim_that_claims_a_date_and_has_none_is_denied() -> None:
    decision = decide(_admissible(source_date=None, date_status=DateStatus.dated))
    assert decision.layer is EvidenceLayer.evaluation_record
    assert CHECK_DATE_RECORDED in decision.checks_failed
    assert decision.notes == ()


def test_an_unrecorded_route_is_denied() -> None:
    decision = decide(_admissible(route_recorded=False))
    assert decision.layer is EvidenceLayer.evaluation_record
    assert decision.checks_failed == (CHECK_ROUTE_RECORDED,)


def test_evaluation_record_is_the_floor_even_when_everything_fails() -> None:
    decision = decide(
        _admissible(
            requested_layer=EvidenceLayer.evaluation_record,
            identity_confirmed=False,
            subject_attribution=EvidenceSubjectAttribution.firm,
            citation_url=None,
            source_date=None,
            route_recorded=False,
        )
    )
    assert decision.layer is EvidenceLayer.evaluation_record
    assert decision.checks_failed == ()
    assert decision.reason == REASON_ADMITTED


@pytest.mark.parametrize("category", list(ClaimCategory))
def test_every_claim_category_resolves_to_a_slot_or_a_known_non_slot_category(
    category: ClaimCategory,
) -> None:
    """A category added with neither a slot nor a non-slot listing would fail admission."""

    assert bool(DEFAULT_CATEGORY_TO_SLOTS[category]) or category in NON_SLOT_CLAIM_CATEGORIES
    decision = decide(_admissible(category=category))
    assert CHECK_CATEGORY_RESOLVES in decision.checks_passed


# ----------------------------------------------------------------------------------------
# The feature layer stays closed in #617
# ----------------------------------------------------------------------------------------


def test_a_score_contribution_request_is_always_denied() -> None:
    decision = decide(_admissible(requested_layer=EvidenceLayer.score_contribution))
    assert decision.layer is EvidenceLayer.evaluation_record
    assert decision.reason == REASON_FEATURE_LAYER_NOT_OPEN
    assert decision.checks_failed == (CHECK_FEATURE_LAYER_OPEN,)


def test_a_decision_cannot_represent_a_score_contribution() -> None:
    with pytest.raises(ValidationError):
        EvidenceAdmissionDecision(
            layer=EvidenceLayer.score_contribution,
            standard_version=ADMISSION_STANDARD_V1.version,
            reason=REASON_ADMITTED,
        )


def test_flipping_the_feature_hook_alone_raises_rather_than_granting_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#618 must open the layer deliberately; the hook is not a back door."""

    monkeypatch.setattr(evidence_admission, "FEATURE_LAYER_OPEN", True)
    with pytest.raises(ValidationError):
        decide(_admissible(requested_layer=EvidenceLayer.score_contribution))


def test_accepted_evidence_cannot_be_granted_with_a_failed_check() -> None:
    with pytest.raises(ValidationError):
        EvidenceAdmissionDecision(
            layer=EvidenceLayer.accepted_evidence,
            standard_version=ADMISSION_STANDARD_V1.version,
            checks_failed=(CHECK_CITATION_PRESENT,),
            reason=REASON_ADMITTED,
        )


# ----------------------------------------------------------------------------------------
# The standard itself
# ----------------------------------------------------------------------------------------


def test_standard_partitions_its_checks_into_the_four_groups() -> None:
    grouped = {group: ADMISSION_STANDARD_V1.checks_in(group) for group in AdmissionCheckGroup}
    assert grouped[AdmissionCheckGroup.subject] == (
        CHECK_IDENTITY_CONFIRMED,
        CHECK_CLAIM_NAMES_SUBJECT,
    )
    assert grouped[AdmissionCheckGroup.claim] == (
        CHECK_CITATION_PRESENT,
        CHECK_DATE_RECORDED,
        CHECK_CATEGORY_RESOLVES,
    )
    assert grouped[AdmissionCheckGroup.provenance] == (CHECK_ROUTE_RECORDED,)
    assert grouped[AdmissionCheckGroup.feature] == (CHECK_FEATURE_LAYER_OPEN,)


def test_layer_required_groups_are_strictly_increasing() -> None:
    assert LAYER_REQUIRED_GROUPS[EvidenceLayer.evaluation_record] == ()
    assert set(LAYER_REQUIRED_GROUPS[EvidenceLayer.accepted_evidence]) < set(
        LAYER_REQUIRED_GROUPS[EvidenceLayer.score_contribution]
    )
    assert AdmissionCheckGroup.feature not in LAYER_REQUIRED_GROUPS[EvidenceLayer.accepted_evidence]


def test_standard_and_decision_are_frozen() -> None:
    with pytest.raises(ValidationError):
        ADMISSION_STANDARD_V1.version = "v2"  # type: ignore[misc]
    decision = decide(_admissible())
    with pytest.raises(ValidationError):
        decision.layer = EvidenceLayer.evaluation_record  # type: ignore[misc]


def test_a_check_id_must_name_its_group() -> None:
    with pytest.raises(ValidationError):
        AdmissionCheck(
            check_id="claim.citation_present",
            group=AdmissionCheckGroup.subject,
            description="mislabelled",
        )


def test_a_standard_must_cover_every_group() -> None:
    with pytest.raises(ValidationError):
        AdmissionStandard(
            version="partial",
            checks=(
                AdmissionCheck(
                    check_id=CHECK_IDENTITY_CONFIRMED,
                    group=AdmissionCheckGroup.subject,
                    description="only one group",
                ),
            ),
        )


def test_a_standard_refuses_duplicate_check_ids() -> None:
    with pytest.raises(ValidationError):
        AdmissionStandard(
            version="dupes",
            checks=ADMISSION_STANDARD_V1.checks + (ADMISSION_STANDARD_V1.checks[0],),
        )


def test_a_custom_standard_version_reaches_the_decision() -> None:
    """#93's handoff and #430's metrics bind a decision to the standard it was taken under."""

    standard = ADMISSION_STANDARD_V1.model_copy(update={"version": "v1-shadow"})
    assert decide(_admissible(), standard).standard_version == "v1-shadow"
