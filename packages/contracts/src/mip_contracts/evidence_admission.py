"""The single route-neutral evidence-admission decision contract (issue #617 S4).

Before this module every route decided admission for itself: the mapper had one rule for a
model-routed claim, the retrieval bridge had ``retain_only`` for a Parallel-routed one, and
the two disagreed about the same sentence depending on which pipe carried it. That is the
defect this contract removes. Admission is a property of the **claim and its evidence**, not
of the pipe: the same claim, with the same citation, the same date and the same attribution,
must reach the same layer whether R1, R4 or a retrieval batch produced it.

Three layers, deliberately separated (:class:`EvidenceLayer`):

* ``evaluation_record`` — everything observed, including material that was refused. It is
  the honest floor: a denial is still a record of what was seen. Never scored, never
  rendered as fact.
* ``accepted_evidence`` — passed the subject, claim and provenance groups. It may resolve a
  slot or create a fact **exactly as a primary claim may**, and no more than that.
* ``score_contribution`` — would need the feature group, which is **closed in this issue**.
  Issue #618 owns opening it. Until then every request for it is denied with
  :data:`REASON_FEATURE_LAYER_NOT_OPEN`, and no decision can carry the layer at all.

**Route neutrality is enforced by the shape, not by discipline.** :func:`decide` accepts no
``call_site`` and no ``provider_name``, :class:`EvidenceAdmissionRequest` forbids extra
fields so neither can be smuggled in as data, and this module imports no ``CallSite``. The
provenance group therefore asks only *whether* a route was recorded — never which one — so
that a route can never be the reason a claim was admitted or refused. Tests in
``packages/contracts/tests/test_evidence_admission.py`` pin all three.

The subject group reuses :data:`mip_contracts.evidence.NON_SUBJECT_ATTRIBUTIONS` rather
than restating it. Relative attribution is a protected surface (a relative's fact never
fills the subject's field); a second copy of that list is exactly where the two would drift.

Nothing here writes, stores or scores. It is a pure function over a frozen request, so a
consumer can evaluate a hypothetical claim without touching a database.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import NON_SLOT_CLAIM_CATEGORIES, ClaimCategory, DateStatus
from .evidence import NON_SUBJECT_ATTRIBUTIONS, EvidenceSubjectAttribution
from .slots import DEFAULT_CATEGORY_TO_SLOTS


class EvidenceLayer(StrEnum):
    """The three admission layers, in increasing order of what they license."""

    evaluation_record = "evaluation_record"
    accepted_evidence = "accepted_evidence"
    score_contribution = "score_contribution"


class AdmissionCheckGroup(StrEnum):
    """The four check groups an :class:`AdmissionStandard` is partitioned into."""

    subject = "subject"
    claim = "claim"
    provenance = "provenance"
    feature = "feature"


class AdmissionCheck(BaseModel):
    """One named, versioned check. ``check_id`` is the durable identifier consumers cite."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    check_id: str = Field(min_length=1)
    group: AdmissionCheckGroup
    description: str = Field(min_length=1)

    @model_validator(mode="after")
    def _id_names_its_group(self) -> AdmissionCheck:
        if not self.check_id.startswith(f"{self.group.value}."):
            raise ValueError(f"check_id {self.check_id!r} must be prefixed with its group")
        return self


class AdmissionStandard(BaseModel):
    """A frozen, versioned set of checks grouped by :class:`AdmissionCheckGroup`.

    ``version`` is the value #93's route-policy handoff and #430's metric definitions read
    to say which standard a stored decision was taken under. A changed rule is a new
    version, never an edited one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str = Field(min_length=1)
    checks: tuple[AdmissionCheck, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _every_group_is_covered(self) -> AdmissionStandard:
        ids = [check.check_id for check in self.checks]
        if len(set(ids)) != len(ids):
            raise ValueError("check_id values must be unique within a standard")
        missing = set(AdmissionCheckGroup) - {check.group for check in self.checks}
        if missing:
            raise ValueError(
                "a standard must name at least one check per group; missing "
                + ", ".join(sorted(group.value for group in missing))
            )
        return self

    def checks_in(self, group: AdmissionCheckGroup) -> tuple[str, ...]:
        """Return the ``check_id`` values in ``group``, in declaration order."""

        return tuple(check.check_id for check in self.checks if check.group is group)


CHECK_IDENTITY_CONFIRMED = "subject.identity_confirmed"
CHECK_CLAIM_NAMES_SUBJECT = "subject.claim_names_subject"
CHECK_CITATION_PRESENT = "claim.citation_present"
CHECK_DATE_RECORDED = "claim.date_recorded"
CHECK_CATEGORY_RESOLVES = "claim.category_resolves"
CHECK_ROUTE_RECORDED = "provenance.route_recorded"
CHECK_FEATURE_LAYER_OPEN = "feature.layer_open"

#: The hook #618 owns. It is a constant here rather than a parameter because #617 does not
#: open scoring: while it is ``False`` no request can reach ``score_contribution``, and the
#: feature check is the single place #618 has to change.
FEATURE_LAYER_OPEN = False

ADMISSION_STANDARD_V1 = AdmissionStandard(
    version="v1",
    checks=(
        AdmissionCheck(
            check_id=CHECK_IDENTITY_CONFIRMED,
            group=AdmissionCheckGroup.subject,
            description="the subject's identity is confirmed (the ambiguity gate has passed)",
        ),
        AdmissionCheck(
            check_id=CHECK_CLAIM_NAMES_SUBJECT,
            group=AdmissionCheckGroup.subject,
            description="the claim names the subject or the household, not a relative or entity",
        ),
        AdmissionCheck(
            check_id=CHECK_CITATION_PRESENT,
            group=AdmissionCheckGroup.claim,
            description="the claim carries a citation",
        ),
        AdmissionCheck(
            check_id=CHECK_DATE_RECORDED,
            group=AdmissionCheckGroup.claim,
            description="the claim carries a source date or is explicitly labelled undated",
        ),
        AdmissionCheck(
            check_id=CHECK_CATEGORY_RESOLVES,
            group=AdmissionCheckGroup.claim,
            description="the category maps to a slot or is a known non-slot category",
        ),
        AdmissionCheck(
            check_id=CHECK_ROUTE_RECORDED,
            group=AdmissionCheckGroup.provenance,
            description="a route was recorded; which route it was is never asked",
        ),
        AdmissionCheck(
            check_id=CHECK_FEATURE_LAYER_OPEN,
            group=AdmissionCheckGroup.feature,
            description="the feature layer is open (owned by issue #618; closed here)",
        ),
    ),
)

#: The groups each layer requires. ``evaluation_record`` requires none, which is the point:
#: refused material is still observed material.
LAYER_REQUIRED_GROUPS: dict[EvidenceLayer, tuple[AdmissionCheckGroup, ...]] = {
    EvidenceLayer.evaluation_record: (),
    EvidenceLayer.accepted_evidence: (
        AdmissionCheckGroup.subject,
        AdmissionCheckGroup.claim,
        AdmissionCheckGroup.provenance,
    ),
    EvidenceLayer.score_contribution: (
        AdmissionCheckGroup.subject,
        AdmissionCheckGroup.claim,
        AdmissionCheckGroup.provenance,
        AdmissionCheckGroup.feature,
    ),
}

REASON_ADMITTED = "admitted"
REASON_EVALUATION_ONLY = "evaluation_record_only"
REASON_FEATURE_LAYER_NOT_OPEN = "feature_layer_not_open"

#: Note emitted when the date check passes on an explicit ``undated`` label rather than on a
#: date. Consumers that cap confidence on undated propositions read this rather than
#: re-deriving it (``mip_contracts.confidence``).
NOTE_UNDATED_EXPLICIT = f"{CHECK_DATE_RECORDED}: undated_explicit"


class EvidenceAdmissionRequest(BaseModel):
    """Everything the standard is allowed to look at.

    The absent fields are the contract: there is no ``call_site``, no ``provider_name`` and
    no model identifier, and ``extra="forbid"`` stops one being carried as an unknown key.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: The layer the caller is asking for. Asking for more than the evidence supports is a
    #: denial, never an error.
    requested_layer: EvidenceLayer
    identity_confirmed: bool
    subject_attribution: EvidenceSubjectAttribution
    category: ClaimCategory
    citation_url: str | None = None
    source_date: date | None = None
    date_status: DateStatus = DateStatus.dated
    #: Whether *a* route was recorded for this claim. Deliberately a boolean: naming the
    #: route would make the route an input to the decision.
    route_recorded: bool = False


class EvidenceAdmissionDecision(BaseModel):
    """The granted layer and the audit of how it was reached.

    ``layer`` is what was **granted**, which is why a denial still carries
    ``evaluation_record``: nothing observed is discarded, it simply does not rise.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    layer: EvidenceLayer
    standard_version: str = Field(min_length=1)
    checks_passed: tuple[str, ...] = ()
    checks_failed: tuple[str, ...] = ()
    reason: str = Field(min_length=1)
    notes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _scoring_stays_closed(self) -> EvidenceAdmissionDecision:
        """#618 is the only gate that may grant a score contribution."""

        if self.layer is EvidenceLayer.score_contribution:
            raise ValueError(
                "score_contribution is closed in issue #617; a decision may never grant it"
            )
        if self.layer is EvidenceLayer.accepted_evidence and self.checks_failed:
            raise ValueError("accepted_evidence cannot be granted with failed checks")
        return self


def _evaluate(
    request: EvidenceAdmissionRequest,
) -> tuple[dict[str, bool], tuple[str, ...]]:
    """Return each check's outcome plus any notes, in standard declaration order."""

    notes: list[str] = []

    dated = request.source_date is not None
    undated_explicit = request.date_status is DateStatus.undated
    if undated_explicit and not dated:
        notes.append(NOTE_UNDATED_EXPLICIT)

    category_resolves = (
        bool(DEFAULT_CATEGORY_TO_SLOTS.get(request.category))
        or request.category in NON_SLOT_CLAIM_CATEGORIES
    )

    return (
        {
            CHECK_IDENTITY_CONFIRMED: request.identity_confirmed,
            CHECK_CLAIM_NAMES_SUBJECT: (
                request.subject_attribution not in NON_SUBJECT_ATTRIBUTIONS
            ),
            CHECK_CITATION_PRESENT: bool(request.citation_url and request.citation_url.strip()),
            CHECK_DATE_RECORDED: dated or undated_explicit,
            CHECK_CATEGORY_RESOLVES: category_resolves,
            CHECK_ROUTE_RECORDED: request.route_recorded,
            CHECK_FEATURE_LAYER_OPEN: FEATURE_LAYER_OPEN,
        },
        tuple(notes),
    )


def decide(
    request: EvidenceAdmissionRequest,
    standard: AdmissionStandard = ADMISSION_STANDARD_V1,
) -> EvidenceAdmissionDecision:
    """Decide which layer ``request`` reaches under ``standard``.

    Pure and total: every request produces a decision, and a request that fails everything
    still reaches ``evaluation_record``. The signature takes no route, no provider and no
    call site, which is what makes the same claim decide identically on every route.
    """

    outcomes, notes = _evaluate(request)
    required_groups = LAYER_REQUIRED_GROUPS[request.requested_layer]
    required_ids = tuple(
        check_id for group in required_groups for check_id in standard.checks_in(group)
    )

    passed = tuple(check_id for check_id in required_ids if outcomes.get(check_id, False))
    failed = tuple(check_id for check_id in required_ids if not outcomes.get(check_id, False))

    # While ``FEATURE_LAYER_OPEN`` is False the feature check always fails, so a
    # ``score_contribution`` request always falls back here. Flipping that constant alone
    # does not open scoring: ``EvidenceAdmissionDecision`` refuses to represent the layer,
    # so the fallback would raise rather than silently grant it. #618 must change both.
    granted = request.requested_layer if not failed else EvidenceLayer.evaluation_record

    if not failed:
        reason = REASON_ADMITTED
    elif request.requested_layer is EvidenceLayer.score_contribution:
        reason = REASON_FEATURE_LAYER_NOT_OPEN
    else:
        reason = REASON_EVALUATION_ONLY

    return EvidenceAdmissionDecision(
        layer=granted,
        standard_version=standard.version,
        checks_passed=passed,
        checks_failed=failed,
        reason=reason,
        notes=notes,
    )


__all__ = [
    "ADMISSION_STANDARD_V1",
    "CHECK_CATEGORY_RESOLVES",
    "CHECK_CITATION_PRESENT",
    "CHECK_CLAIM_NAMES_SUBJECT",
    "CHECK_DATE_RECORDED",
    "CHECK_FEATURE_LAYER_OPEN",
    "CHECK_IDENTITY_CONFIRMED",
    "CHECK_ROUTE_RECORDED",
    "FEATURE_LAYER_OPEN",
    "LAYER_REQUIRED_GROUPS",
    "NOTE_UNDATED_EXPLICIT",
    "REASON_ADMITTED",
    "REASON_EVALUATION_ONLY",
    "REASON_FEATURE_LAYER_NOT_OPEN",
    "AdmissionCheck",
    "AdmissionCheckGroup",
    "AdmissionStandard",
    "EvidenceAdmissionDecision",
    "EvidenceAdmissionRequest",
    "EvidenceLayer",
    "decide",
]
