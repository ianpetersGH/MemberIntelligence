"""The scoring admission registry (issues #259 and #618; ADR-0025, epic #614).

Issue #259 built the single admission gate between the repeatable evidence layer (ADR-0021)
and the light score: every candidate output of #250–#258 and #283, classified into exactly
one of five classes, with its lineage, its rationale, its deduplication key, the proxies it
was reviewed against, and — for anything ever admitted — a rollback criterion recorded
*before* admission. Issue #618 keeps that gate and finishes it.

**Every one of the 41 rows now carries its own recorded disposition** (:class:`Disposition`).
#259 shipped one blanket posture — nothing admitted, because nothing had been measured — and
epic #614's ruling is that the blanket is the problem in either direction: a blanket
admission of all 41 candidates and a blanket refusal of all 41 are the same failure to
decide. So this registry admits fourteen rows with a builder, a dimension, a dedup group, a
rollback criterion and a named decision line; registers six as eligible for a measured,
reversible trial under #622; closes six with the *kind* of reason that closes each; merges
three into rows or contract fields that already carry them; keeps three as operator context;
and keeps nine canonical slots as they are.

What does not change is the structure: **nothing scores without a recorded admission
decision.** Epic #614 changes who records it (automatically, under #622's trial, adoption
and rollback criteria) and what may be admitted (the family-capacity, lineage, life-stage,
education and shared-school lanes of C17–C34), never whether a decision is recorded. Opening
a lane to testing moves nothing into the subject's own fields either: a relative's fact, a
company's asset and a non-profiled partner's affinity stay under their own attribution,
separately named and separately weighted, which is #616's boundary and is untouched here.

Five properties are structural rather than conventional:

* **The module imports no domain layer.** Not :mod:`mip_contracts.evidence`, not
  :mod:`mip_contracts.roles`, not the three projections, not
  :mod:`mip_contracts.person_profile`, and not :mod:`mip_contracts.assessment`. Lineage,
  builders and dimensions travel as **strings** (:attr:`CandidateFeature.input_projection`,
  :attr:`CandidateFeature.lineage`, :attr:`CandidateFeature.builder_id`,
  :data:`SIX_DIMENSIONS`), resolved by the tests that exercise them. A registry that reached
  into the domain modules from a scoring-adjacent surface would defeat exactly the closure
  #250–#256 each shipped a test for, and it would give :mod:`mip_scoring` a transitive path
  to the evidence layer the moment anyone imported the registry.
* **A row that reaches the scoring surface cannot exist without a rollback criterion**, a
  recorded decision reference, a builder and a target dimension — for a trial-eligible row
  as much as for an admitted one. "A feature admitted without a rollback criterion cannot be
  un-admitted honestly" (spec §3.6) is a construction error.
* **A closed row cannot be admitted at all**, by validator, whatever a later calibration
  result says, and it must record *how* it is closed (:class:`ClosureKind`): a factual
  error, a structural invariant, or a source-specific legal exclusion. The three are not
  interchangeable, and the last is scoped to a source rule rather than to a subject category.
* **A hard-bar proxy reaches no admitted row, and a testable proxy reaches one only with the
  evaluation that measured it** (:attr:`CandidateFeature.evaluation_ref`). #259 reviewed
  seven proxies and barred all seven; #618 separates the three that are facts about
  reporting or eligibility invariants from the four that were untested hypotheses.
* **Raw source count is not a qualifier.** :data:`ADMISSIBLE_QUALIFIERS` and
  :data:`INADMISSIBLE_QUALIFIERS` are disjoint and the second contains ``raw_source_count``,
  ``distinct_source_urls``, ``evidence_record_count`` and ``public_mention_volume``.
  Confidence and recency qualify a factor; volume never does (#259's posture; ADR-0021 §3).

The dispositions' *content* — which row landed where and why — is ADR-0025 as amended by
``specs/epic-614/618-disposition-matrix.md``. This module is the machine-readable half; a
test parses the document and compares it row by row, and
``specs/evidence/issue-259/feature-registry.csv`` is generated from here.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, model_validator


class FeatureClass(StrEnum):
    """The five classes every candidate output must land in exactly one of (#259).

    The order is the order of decreasing reach. ``canonical_scoring_factor`` is one of the
    frozen 15 slots in :data:`mip_contracts.slots.SLOT_SPECS`; a *new* one needs the
    1-of-101 bar ADR-0021 §1 sets, which one claim in the whole Issue #239 corpus meets.
    """

    #: A slot in the frozen inventory, resolved by a fact, carrying a weight.
    canonical_scoring_factor = "canonical_scoring_factor"
    #: A derived quantity over the evidence layer, bounded and capped, eligible for
    #: calibration. Eligible is not admitted.
    bounded_derived_feature = "bounded_derived_feature"
    #: May only ever raise. Its absence is UNKNOWN and costs nothing.
    boost_only_affinity_signal = "boost_only_affinity_signal"
    #: Rendered to an operator, read by no score. Display is not neutral (spec §5), so this
    #: class still carries a framing obligation.
    display_context_only = "display_context_only"
    #: Barred from the model. Not "gated", not "pending calibration".
    prohibited_from_scoring = "prohibited_from_scoring"


class AdmissionState(StrEnum):
    """Whether a candidate has been admitted to the score, and under what lifecycle.

    #259 froze two members because it admitted nothing and wanted no place to hide a
    half-admitted feature. Epic #614 keeps the rail that made that true — *nothing scores
    without a recorded admission decision* — and adds the two states a **measured,
    reversible** trial needs: :attr:`trial`, whose measurements are produced and recorded
    but whose contribution is bounded by the trial's own rollback criterion, and
    :attr:`rolled_back`, which is what a withdrawn trial looks like afterwards. Neither is
    a flag and neither is "pending calibration": both require the same recorded decision,
    rollback criterion, builder and target dimension that :attr:`admitted` requires.

    ``trial`` is entered and left **automatically** under #622's criteria. #618 registers
    which rows are eligible (:attr:`Disposition.trial_under_622`); it opens no trial itself,
    so every trial-eligible row in this registry is still ``not_admitted``.
    """

    not_admitted = "not_admitted"
    trial = "trial"
    admitted = "admitted"
    rolled_back = "rolled_back"


#: Every state in which a feature's measurements may reach a rank. Each one carries the
#: same recorded-decision obligation; the structure #259 froze is which states exist, not
#: how many.
SCORING_LIFECYCLE_STATES: frozenset[AdmissionState] = frozenset(
    {AdmissionState.trial, AdmissionState.admitted, AdmissionState.rolled_back}
)


class FeatureStatus(StrEnum):
    """What kind of producer computes an admitted feature's value.

    String-mirrored from #601's ``mip_contracts.assessment.MeasurementKind`` rather than
    imported: this module imports no other module (see the module docstring), and the
    mirror is asserted against the real enum by
    ``test_issue_259_calibration.py::test_the_registry_vocabulary_mirrors_the_six_dimension_contract``.
    """

    descriptive = "descriptive"
    provisional_heuristic = "provisional_heuristic"
    fitted = "fitted"


class ClosureKind(StrEnum):
    """Why a candidate stays closed. Three kinds, deliberately not one.

    #259 wrote one undifferentiated "prohibited" class, which made a measurement error and
    a structural rule look like the same objection and left nowhere to record a
    source-specific legal limit. Epic #614 separates them so a closure can be argued with
    on its own terms — and so that "we measured this and it was wrong" is never mistaken
    for "no one has looked".
    """

    #: The candidate measures something other than what it claims to measure. Evidence can
    #: overturn this one: it is a claim about the world.
    factual_error = "factual_error"
    #: The candidate contradicts a frozen invariant (unknown is never negative; a record
    #: never resolves a slot; one event, one credit). Evidence does not overturn this.
    structural_invariant = "structural_invariant"
    #: A named source's terms or a statute forbid this use of this input. Scoped to the
    #: source, not to the subject category (the Enformion GLBA stop rule, FCRA rank-never-
    #: gates). No row uses it today; the class exists so a source rule has somewhere to go
    #: that is not a subject-category ban.
    legal_exclusion = "legal_exclusion"


class Disposition(StrEnum):
    """What epic #618 decided about one registry row.

    Every one of the 41 rows carries exactly one. There is no default and no "unreviewed":
    a row with no disposition is unconstructible.
    """

    #: Admitted, computed by a descriptive producer (it reports what the evidence says).
    admit_descriptive = "admit_descriptive"
    #: Admitted, computed by a producer with an unfitted constant in it (a cap, a
    #: saturation point, a band edge). Provisional is a statement about the producer, not
    #: about the admission.
    admit_provisional_heuristic = "admit_provisional_heuristic"
    #: Eligible for a measured, reversible trial under #622's criteria. Not admitted here.
    trial_under_622 = "trial_under_622"
    #: Stays out of the score, with a :class:`ClosureKind` saying which kind of reason.
    keep_closed = "keep_closed"
    #: Absorbed by another row or by a contract surface; not separately measured.
    merge_into_other = "merge_into_other"
    #: Rendered to an operator, read by no score.
    context_only = "context_only"
    #: One of the frozen 15 slots, kept as it is. The slot's weight is the scoring engine's;
    #: this registry adds no builder for it.
    keep_canonical = "keep_canonical"


#: The six dimensions of the #601 contract, as strings. Strings rather than an import for
#: the same reason lineage is dotted text: this module must stay importable from
#: :mod:`mip_scoring` without dragging a domain layer behind it.
SIX_DIMENSIONS: tuple[str, ...] = (
    "capacity",
    "engagement",
    "use_case_fit",
    "regional_attachment",
    "member_relationships",
    "buying_readiness",
)

#: What :attr:`CandidateFeature.target_dimension` may name. ``"all"`` mirrors #601's
#: ``assessment_dispositions.DimensionScope`` literal and belongs to the two rows that
#: qualify or aggregate every dimension rather than living in one (C04, C41).
DIMENSION_SCOPES: tuple[str, ...] = (*SIX_DIMENSIONS, "all")


class ScoringUnit(StrEnum):
    """What the feature would be computed over (#283 changed this for every candidate)."""

    profile = "profile"
    household = "household"
    #: Computed per profile and projected to the household by max/OR (ADR-0023 §4).
    profile_projected_to_household = "profile_projected_to_household"
    #: Not computed at all — a display or audit surface.
    none = "none"


class ProxyReview(BaseModel):
    """One reviewed input, with the rule it was reviewed against and what the review found.

    Replaces #259's ``ProhibitedProxy``. #259 reviewed seven inputs and barred all seven,
    which recorded the review but lost the distinction between the two things it found.
    Three of the seven are barred *because of what they measure*: they are counts of
    reporting, or an eligibility input no result can justify. Four are hypotheses that were
    never tested — plausible proxies for something real, refused because nobody had
    measured them, which is a reason to test rather than a reason to bar.

    :attr:`kind` records which. ``hard_bar`` is unreviewable by evidence and no admitted
    feature may name it. ``testable`` may be carried by a trial-eligible row, and may reach
    an ``admitted`` row only with an :attr:`CandidateFeature.evaluation_ref` naming the
    evaluation that measured it. Opening a proxy to testing moves nothing into the
    subject's own fields: a relative's fact stays the relative's under its own attribution
    whatever a proxy review concludes.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    rule: str
    basis: str
    kind: Literal["hard_bar", "testable"]
    #: For a hard bar, which kind of objection it is. ``None`` for a testable proxy.
    closure_kind: ClosureKind | None = None

    @model_validator(mode="after")
    def _hard_bars_say_why(self) -> ProxyReview:
        if self.kind == "hard_bar" and self.closure_kind is None:
            raise ValueError(f"hard-bar proxy {self.key!r} must record a ClosureKind")
        if self.kind == "testable" and self.closure_kind is not None:
            raise ValueError(f"testable proxy {self.key!r} is not closed and records no kind")
        return self


#: The seven inputs #259 reviewed, re-reviewed by #618 into hard bars and testable proxies.
#: A candidate naming a hard bar in :attr:`CandidateFeature.proxy_inputs` cannot be admitted
#: (:func:`prohibited_proxy_violations`); a candidate naming a testable proxy can only be
#: admitted with a recorded evaluation (:func:`unreviewed_testable_proxies`).
PROXY_REVIEWS: tuple[ProxyReview, ...] = (
    ProxyReview(
        key="age",
        kind="testable",
        rule=(
            "Exact age is never a direct numerical feature and no age cliff or age penalty "
            "exists. #618 opens the life-stage question to testing: a dated, sourced age "
            "observation may carry a years value with an interval, under the subject's own "
            "attribution, and any threshold or band lives in an explanation rather than in "
            "a producer."
        ),
        basis="ADR-0020 §2.1, §5; ADR-0022 §5; reopened to testing by epic #614 (C17-C34)",
    ),
    ProxyReview(
        key="school_prestige",
        kind="testable",
        rule=(
            "No institution ranking may be derived from a name, a selectivity guess or a "
            "reputation impression. #618 opens the question only through a sourced "
            "institution-characteristics table; with no table the measurement is "
            "unavailable, which is unknown and never low."
        ),
        basis="#256 spec Ground Rule 8; reopened to testing by epic #614 (C33)",
    ),
    ProxyReview(
        key="extended_family_assets",
        kind="testable",
        rule=(
            "A relative's asset, parcel, firm or foundation never fills the subject's "
            "capacity, liquidity, property or philanthropic field, and #616's attribution "
            "boundary is untouched by this review. #618 opens the separate question of "
            "whether family resources, carried under their own relative attribution and "
            "never summed into the subject's, predict membership fit."
        ),
        basis="ADR-0022 §4, §7; reopened to testing by epic #614 (C23, C28)",
    ),
    ProxyReview(
        key="organization_prestige",
        kind="testable",
        rule=(
            "Firm, fund and foundation scale is not personal capacity and is never merged "
            "into it. #618 opens the question of whether affiliated-entity scale, carried "
            "under a company attribution at zero capacity weight, is worth anything as a "
            "separately named proxy."
        ),
        basis="ADR-0022 §7; epic #260 binding principle; reopened to testing by #614 (C19)",
    ),
    ProxyReview(
        key="public_profile_volume",
        kind="hard_bar",
        closure_kind=ClosureKind.factual_error,
        rule=(
            "How much has been published about a household is a fact about the press, not "
            "about the household. Low visibility is UNKNOWN and never negative. This is a "
            "measurement error, not an untested hypothesis: the corpus shows identical "
            "underlying evidence valued up to 28% differently by coverage alone."
        ),
        basis="slots.public_profile_prominence; #259 statement of the problem",
    ),
    ProxyReview(
        key="marital_status",
        kind="hard_bar",
        closure_kind=ClosureKind.structural_invariant,
        rule=(
            "Marital status is never an eligibility input and is never inferred from a "
            "shared address, a shared surname or a co-listed donor line. Epic #614 removed "
            "blanket subject-category exclusions from collection; this is a scoring "
            "invariant, not a collection ban, and it is untouched by that removal."
        ),
        basis="ADR-0020 §6.5; ADR-0022 §6 action 3",
    ),
    ProxyReview(
        key="researchability",
        kind="hard_bar",
        closure_kind=ClosureKind.factual_error,
        rule=(
            "Whether the public web happened to publish about a person may stratify a "
            "measurement and may never enter a feature. Missing evidence stays UNKNOWN — "
            "it is not poor opportunity and it is not a blocked system."
        ),
        basis="FR8; ADR-0021 §2; #256 spec §5.1; epic #614 missing-is-unknown rule",
    ),
)

#: Every reviewed proxy key. Naming a key outside this set on a registry row is refused.
PROXY_REVIEW_KEYS: frozenset[str] = frozenset(review.key for review in PROXY_REVIEWS)

#: Barred from every admitted feature, at any evidence.
HARD_BAR_PROXY_KEYS: frozenset[str] = frozenset(
    review.key for review in PROXY_REVIEWS if review.kind == "hard_bar"
)

#: Open to a measured trial, and to admission with a recorded evaluation.
TESTABLE_PROXY_KEYS: frozenset[str] = frozenset(
    review.key for review in PROXY_REVIEWS if review.kind == "testable"
)

#: What may qualify a factor's contribution. Both are statements about *the evidence for one
#: event*: how sure the producer is, and how recently a source said it.
ADMISSIBLE_QUALIFIERS: frozenset[str] = frozenset({"confidence", "recency"})

#: What may never qualify a factor. Every member is a count of *reporting*, not of facts.
#: Ten articles about one acquisition are one acquisition (ADR-0021 §3).
INADMISSIBLE_QUALIFIERS: frozenset[str] = frozenset(
    {
        "raw_source_count",
        "distinct_source_urls",
        "evidence_record_count",
        "public_mention_volume",
        "claim_count",
    }
)

#: The only key any admitted feature may count by, at profile level and across profiles.
DEDUPLICATION_KEY = "underlying_event_key"

#: the operator's 2026-08-14 staleness ruling, ruled once across #252–#254 and restated here because
#: decay is a scoring parameter and therefore lands on this surface (spec §8 item 2).
#: Nothing decays negative; staleness withdraws the present tense at read time and edits no
#: record. ADR-0025 §2 rules this the single decay policy for every admitted feature.
DECAY_POLICY = (
    "read-time withdrawal of the present tense past the ADR-0017 180-day refresh window; "
    "no record is edited, no value decays negative, and an unestablished current record is "
    "UNKNOWN rather than absent"
)


#: Dispositions that put a builder behind a row: it produces a measurement, or is registered
#: to produce one under a #622 trial.
PRODUCING_DISPOSITIONS: frozenset[Disposition] = frozenset(
    {
        Disposition.admit_descriptive,
        Disposition.admit_provisional_heuristic,
        Disposition.trial_under_622,
    }
)

#: Dispositions whose rows this registry admits to the score.
ADMITTING_DISPOSITIONS: frozenset[Disposition] = frozenset(
    {Disposition.admit_descriptive, Disposition.admit_provisional_heuristic}
)

#: The blocker every trial-eligible row carries, so "eligible" is never read as "running".
TRIAL_BLOCKER = "#622 trial"


class CandidateFeature(BaseModel):
    """One candidate output of #250–#258 or #283, classified and dispositioned.

    Frozen, and validated so the things that make a disposition honest cannot be omitted:

    * every row carries a :class:`Disposition` — there is no default and no "unreviewed",
      so neither a blanket admission nor a blanket refusal is constructible;
    * a closed row says *how* it is closed (:class:`ClosureKind`) and cannot be admitted;
    * a row that produces a measurement carries the builder that produces it, the dimension
      it feeds, the rollback criterion, and the recorded decision that put it there;
    * a hard-bar proxy reaches no admitted, trial or rolled-back row, and a testable proxy
      reaches an admitted row only with the evaluation that measured it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: Stable identifier. Never a slot name — see :func:`registry_keys_are_not_slot_names`.
    key: str = Field(min_length=3)
    #: The register position, ``C01``–``C41``, in bijection with the 41 keys. It is how the
    #: disposition matrix document, the generated CSV and this registry name the same row.
    register_id: str = Field(pattern=r"^C\d{2}$")
    title: str = Field(min_length=3)
    #: The issue whose work produced this candidate ("#252", "#283", …).
    source_issue: str
    classification: FeatureClass
    unit: ScoringUnit
    #: What #618 decided about this row. Every row has one.
    disposition: Disposition
    admission: AdmissionState = AdmissionState.not_admitted
    #: Dotted identifiers naming where the candidate's inputs live. Strings, never imports.
    lineage: tuple[str, ...] = ()
    #: The dotted identifier of the projection function that would compute this feature's
    #: input, when one exists. The dedup, source-volume and quiet-profile property tests
    #: resolve this by name and exercise it.
    input_projection: str | None = None
    #: The dotted ``mip_features.<module>.<BUILDER>`` identifier of the producer. A string:
    #: this module imports no runtime package, and `mip-features` is a separate component.
    builder_id: str | None = None
    #: The key the builder's measurement carries, which is what #596 filters on. Distinct
    #: from :attr:`key`, which is this register's historical identifier.
    measurement_key: str | None = None
    #: One of :data:`DIMENSION_SCOPES`: a dimension, or ``"all"`` for the two rows that
    #: qualify or aggregate every dimension rather than living in one.
    target_dimension: str | None = None
    #: Further dimensions this row's measurement feeds. The primary lane is
    #: :attr:`target_dimension`; the matrix document carries the reasoning for both.
    secondary_dimensions: tuple[str, ...] = ()
    #: :class:`FeatureStatus` as a string; ``None`` for a row that produces no measurement.
    status: str | None = None
    #: Required on every ``prohibited_from_scoring`` row: which kind of reason closes it.
    closure_kind: ClosureKind | None = None
    #: Which ``underlying_event_key`` semantics apply. Always :data:`DEDUPLICATION_KEY` for
    #: anything countable; ``None`` for a candidate that counts nothing.
    dedup_key: str | None = DEDUPLICATION_KEY
    #: The group whose events are counted once ("one event, one credit per dimension").
    #: Two producing rows in one group never take a second credit for the same event.
    dedup_group: str | None = None
    #: For ``merge_into_other``: the registry key that carries this row's content instead.
    merged_into: str | None = None
    #: Reviewed proxy keys this candidate's inputs would carry.
    proxy_inputs: tuple[str, ...] = ()
    #: The #622 evaluation that measures a testable proxy this row carries. Required before
    #: an admitted row may name one.
    evaluation_ref: str | None = None
    #: One paragraph. Why this class, this disposition, and not the neighbouring one.
    rationale: str = Field(min_length=20)
    #: What would have to exist before this candidate could be measured. Empty means the
    #: analysis is available today; a trial-eligible row always carries :data:`TRIAL_BLOCKER`.
    blocked_on: tuple[str, ...] = ()
    #: Required before admission or trial registration; refused otherwise.
    rollback_criterion: str | None = None
    #: The recorded decision, ``LOG.md:<date>:#618:<key>`` for the rows #618 dispositions
    #: onto the scoring surface.
    admission_decision_ref: str | None = None
    #: Registry-row version. #622 increments it when it adopts or rolls a row back.
    version: int = Field(default=1, ge=1)
    #: The version a rollback returns to; required once :attr:`admission` is ``rolled_back``.
    rollback_to_version: int | None = None

    @model_validator(mode="after")
    def _closure_is_stated(self) -> CandidateFeature:
        if self.classification is FeatureClass.prohibited_from_scoring:
            if self.closure_kind is None:
                raise ValueError(
                    f"{self.key!r} is closed to scoring and must say which kind of reason "
                    "closes it: a factual error, a structural invariant, or a "
                    "source-specific legal exclusion (#618 §3.2 rule 8)"
                )
            if self.admission in SCORING_LIFECYCLE_STATES:
                raise ValueError(
                    f"{self.key!r} is prohibited from scoring and cannot be admitted; the "
                    "frozen invariants outrank any calibration result (#259 §2)"
                )
        elif self.closure_kind is not None:
            raise ValueError(
                f"{self.key!r} names a closure kind without being closed to scoring: a "
                "closure kind is the reason a prohibited row is prohibited"
            )
        return self

    @model_validator(mode="after")
    def _disposition_matches_the_row(self) -> CandidateFeature:
        if (
            self.disposition is Disposition.keep_closed
            and self.classification is not FeatureClass.prohibited_from_scoring
        ):
            raise ValueError(
                f"{self.key!r} is dispositioned keep_closed but is not classified "
                "prohibited_from_scoring"
            )
        if (
            self.disposition is Disposition.keep_canonical
            and self.classification is not FeatureClass.canonical_scoring_factor
        ):
            raise ValueError(
                f"{self.key!r} may only be dispositioned keep_canonical if it is a "
                "canonical_scoring_factor: keep_canonical means one of the frozen 15 slots "
                "stays as it is"
            )
        if self.disposition is Disposition.merge_into_other and not self.merged_into:
            raise ValueError(
                f"{self.key!r} is dispositioned merge_into_other and must name the registry "
                "key that carries its content instead"
            )
        if self.disposition is not Disposition.merge_into_other and self.merged_into:
            raise ValueError(f"{self.key!r} names merged_into without merging into anything")
        if self.disposition is Disposition.trial_under_622:
            if self.admission is not AdmissionState.not_admitted:
                raise ValueError(
                    f"{self.key!r} is registered as trial-eligible and stays not_admitted "
                    "until #622 measures it: #618 registers, #622 admits"
                )
            if TRIAL_BLOCKER not in self.blocked_on:
                raise ValueError(
                    f"{self.key!r} is trial-eligible and must carry {TRIAL_BLOCKER!r} in "
                    "blocked_on, so eligible is never read as running"
                )
        if self.disposition in ADMITTING_DISPOSITIONS:
            if self.admission is not AdmissionState.admitted:
                raise ValueError(
                    f"{self.key!r} is dispositioned {self.disposition.value} and must be "
                    "admitted: a disposition to admit that leaves the row unadmitted records "
                    "nothing"
                )
            expected = (
                FeatureStatus.descriptive
                if self.disposition is Disposition.admit_descriptive
                else FeatureStatus.provisional_heuristic
            )
            if self.status != expected.value:
                raise ValueError(
                    f"{self.key!r} is dispositioned {self.disposition.value} and must carry "
                    f"status={expected.value!r}"
                )
        return self

    @model_validator(mode="after")
    def _production_is_specified(self) -> CandidateFeature:
        produces = (
            self.disposition in PRODUCING_DISPOSITIONS or self.admission in SCORING_LIFECYCLE_STATES
        )
        if produces:
            missing = sorted(
                name
                for name, value in (
                    ("admission_decision_ref", self.admission_decision_ref),
                    ("builder_id", self.builder_id),
                    ("measurement_key", self.measurement_key),
                    ("rollback_criterion", self.rollback_criterion),
                    ("status", self.status),
                    ("target_dimension", self.target_dimension),
                )
                if not value
            )
            if missing:
                raise ValueError(
                    f"{self.key!r} reaches the scoring surface and must record {missing}: a "
                    "feature admitted or trialled without a builder, a dimension, a rollback "
                    "criterion and the decision that recorded it cannot be un-admitted "
                    "honestly (#259 spec §3.6; #618)"
                )
            if self.builder_id is not None and not self.builder_id.startswith("mip_features."):
                raise ValueError(
                    f"{self.key!r} names builder_id {self.builder_id!r}, which is not a "
                    "dotted mip_features.<module>.<BUILDER> identifier"
                )
            if self.status not in {status.value for status in FeatureStatus}:
                raise ValueError(f"{self.key!r} names an unknown status {self.status!r}")
        else:
            for name, value in (
                ("builder_id", self.builder_id),
                ("measurement_key", self.measurement_key),
                ("status", self.status),
            ):
                if value:
                    raise ValueError(
                        f"{self.key!r} produces no measurement and must not name {name}"
                    )
        if self.admission is AdmissionState.rolled_back and self.rollback_to_version is None:
            raise ValueError(f"{self.key!r} is rolled back and must name the version it returns to")
        return self

    @model_validator(mode="after")
    def _dimensions_are_known(self) -> CandidateFeature:
        named = [name for name in (self.target_dimension, *self.secondary_dimensions) if name]
        unknown = sorted(set(named) - set(DIMENSION_SCOPES))
        if unknown:
            raise ValueError(f"{self.key!r} names dimensions outside DIMENSION_SCOPES: {unknown}")
        if self.target_dimension is None and self.secondary_dimensions:
            raise ValueError(
                f"{self.key!r} names secondary dimensions without a primary target dimension"
            )
        if self.target_dimension in self.secondary_dimensions:
            raise ValueError(f"{self.key!r} repeats its target dimension in secondary_dimensions")
        return self

    @model_validator(mode="after")
    def _proxy_inputs_are_reviewed(self) -> CandidateFeature:
        unknown = sorted(set(self.proxy_inputs) - PROXY_REVIEW_KEYS)
        if unknown:
            raise ValueError(
                f"{self.key!r} names proxy inputs that are not in PROXY_REVIEWS: {unknown}. "
                "A proxy worth naming on a feature is worth naming in the review."
            )
        testable = sorted(set(self.proxy_inputs) & TESTABLE_PROXY_KEYS)
        if self.admission in SCORING_LIFECYCLE_STATES:
            hard = sorted(set(self.proxy_inputs) & HARD_BAR_PROXY_KEYS)
            if hard:
                raise ValueError(
                    f"{self.key!r} cannot be admitted while naming hard-bar proxy inputs "
                    f"{hard}: no measurement turns a count of reporting into a fact about a "
                    "household (#259 spec §3.5; #618 §3.2 rule 6)"
                )
            if testable and not self.evaluation_ref:
                raise ValueError(
                    f"{self.key!r} cannot be admitted while naming testable proxy inputs "
                    f"{testable} without an evaluation_ref: a testable proxy is a hypothesis, "
                    "admitted only alongside the #622 evaluation that measures it"
                )
        if self.evaluation_ref and not testable:
            raise ValueError(
                f"{self.key!r} names an evaluation_ref without carrying a testable proxy"
            )
        return self

    @model_validator(mode="after")
    def _counted_rows_name_their_dedup_group(self) -> CandidateFeature:
        if (
            self.disposition in PRODUCING_DISPOSITIONS
            and self.dedup_key is not None
            and not self.dedup_group
        ):
            raise ValueError(
                f"{self.key!r} counts events and must name the dedup group whose events are "
                "counted once: one underlying event, one credit per dimension"
            )
        return self


def _feature(**kwargs: object) -> CandidateFeature:
    return CandidateFeature.model_validate(kwargs)


# ---------------------------------------------------------------------------------------
# The registry. Every row's rationale is ADR-0025's; this is the machine-readable copy.
# ---------------------------------------------------------------------------------------

CANDIDATE_FEATURE_REGISTRY: tuple[CandidateFeature, ...] = (
    # --- #250 / #258: the evidence layer itself -----------------------------------------
    _feature(
        key="evidence-record-count",
        register_id="C01",
        disposition=Disposition.keep_closed,
        closure_kind=ClosureKind.factual_error,
        title="Count of retained evidence records",
        source_issue="#250",
        classification=FeatureClass.prohibited_from_scoring,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.evidence.EvidenceRecord",),
        dedup_key=None,
        proxy_inputs=("public_profile_volume", "researchability"),
        rationale=(
            "A record count is a count of reporting. The corpus makes the size of the error "
            "measurable: 101 claims describe 81 distinct underlying events, and the "
            "compression is uneven — 1.08 claims per event for one household and 1.38 for "
            "another — so identical underlying evidence is valued up to 28% differently by "
            "who was written about more often. Ranking by claim count and by distinct-event "
            "count happens to coincide across these five households, and five is not enough to "
            "condemn a count on rank alone; the valuation error is what condemns it, and it "
            "runs one way."
        ),
    ),
    _feature(
        key="distinct-underlying-event-count",
        register_id="C02",
        disposition=Disposition.merge_into_other,
        merged_into="confidence-and-recency-qualification",
        title="Count of distinct underlying events",
        source_issue="#250",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=(
            "mip_contracts.evidence.EvidenceRecord.underlying_event_key",
            "mip_contracts.role_projection.distinct_underlying_events",
            "mip_contracts.financial_projection.distinct_financial_events",
            "mip_contracts.regional_projection.embeddedness_events",
        ),
        input_projection="mip_contracts.role_projection.distinct_underlying_events",
        rationale=(
            "The only countable shape that survives the dedup invariant: two sources for one "
            "board seat are one event, and a joint event named in both adults' footprints is "
            "one event for the household. Eligible for calibration in principle and admitted "
            "in no form here — a raw event count is still a researchability measure until it "
            "is bounded per dimension and shown not to move rank with source volume."
        ),
        blocked_on=(
            "a second cohort, so event counts can be compared across households researched "
            "under different footprint depths",
            "outcome labels, so a count's direction can be checked rather than assumed",
        ),
    ),
    _feature(
        key="contradiction-state-as-penalty",
        register_id="C03",
        disposition=Disposition.keep_closed,
        closure_kind=ClosureKind.structural_invariant,
        title="Contradicted or unresolved evidence as a negative signal",
        source_issue="#258",
        classification=FeatureClass.prohibited_from_scoring,
        unit=ScoringUnit.none,
        lineage=(
            "mip_contracts.evidence.EvidenceTemporalStatus.contradicted",
            "mip_contracts.evidence.EvidenceScoringEligibility.requires_human_resolution",
        ),
        dedup_key=None,
        rationale=(
            "Contradicted evidence never scores positively (ADR-0021 §6) and the symmetric "
            "temptation — scoring it negatively — is worse: it would make an unresolved "
            "research conflict a fact about the household. Nine of the 101 claims are "
            "contradicted and three await a human; all twelve are the system saying it does "
            "not know, which is UNKNOWN and never negative."
        ),
    ),
    _feature(
        key="confidence-and-recency-qualification",
        register_id="C04",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.qualification.EVIDENCE_QUALIFICATION",
        measurement_key="evidence_qualification",
        target_dimension="all",
        rollback_criterion=(
            "uncertainty intervals stop widening when a claim's only source is withdrawn, or corroboration from the same underlying event lowers an interval"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:confidence-and-recency-qualification",
        dedup_key=None,
        title="Confidence and recency as a factor qualifier",
        source_issue="#258",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.profile,
        lineage=(
            "mip_contracts.light_score.LightScoreFactor.confidence",
            "mip_contracts.light_score.LightScoreFactor.as_of_month",
            "mip_contracts.role_projection.is_established_current",
        ),
        input_projection="mip_contracts.role_projection.is_established_current",
        rationale=(
            "The one qualification shape #259's posture permits: how sure the producer is and "
            "how recently a source said it, both being statements about the evidence for one "
            "event rather than about how many outlets repeated it. The light-score factor "
            "already carries exactly these two fields and carries no count field at all, so "
            "the payload cannot express the inadmissible form."
            " #618 (C04): Confidence and recency qualify a value and never become one. Admitted as "
            "the uncertainty and source-interval fields every measurement carries; corroboration "
            "narrows an interval only across distinct events. Admitted as "
            "`evidence_qualification` under disposition `admit_descriptive`, target dimension "
            "`all`; the decision is recorded at LOG.md:2026-09-09:#618:confidence-and-recency- "
            "qualification."
        ),
    ),
    # --- #251: the corpus's own dispositions --------------------------------------------
    _feature(
        key="regional-property-tie-from-joint-instrument",
        register_id="C05",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.regional.REGIONAL_PROPERTY_HOLDING",
        measurement_key="regional_property_holding",
        target_dimension="regional_attachment",
        dedup_group="regional.property",
        rollback_criterion=(
            "a household is credited for an instrument on which neither the subject nor a profiled household adult is a named holder"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:regional-property-tie-from-joint-instrument",
        title="regional_property_tie resolved from a joint assessment roll",
        source_issue="#251",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=(
            "internal-evaluation/claim-matrix:run-d5e43c4b38b9-c1",
            "mip_contracts.slots.SLOT_SPECS:regional_property_tie",
            "mip_contracts.regional_projection.profiles_grounded_by",
        ),
        input_projection="mip_contracts.regional_projection.candidate_slot_for_tie",
        rationale=(
            "The corpus's only scoring-eligible row and the only candidate that meets ADR-0021 "
            "§1's 1-of-101 bar: the subject is himself a named owner on the instrument, so the "
            "slot is grounded on his own presence and not his wife's (ADR-0022 §3). It resolves "
            "an *existing* slot rather than adding one. Not admitted here, and as of 2026-08-15 "
            "exactly one precondition is live, which is still not this issue's to satisfy: a "
            "record has never resolved a slot in this architecture — only a fact does — so "
            "admission needs a producer that writes the fact, and candidate_slot_for_tie stays "
            "an audit string with no code path to store.resolve. The other precondition this "
            "row used to carry — quarantine under named_slot_semantic_mismatch until the "
            "check_named_slot_semantics() co-ownership fix lands — is spent: that fix merged in "
            "#274 on 2026-08-14, ADR-0021 §7's follow-up 2 records it as done, and this row was "
            "one of the two the fix recovers. Corrected under #313; see ADR-0025 §3.4's dated "
            "correction note. Retiring a spent blocker admits nothing, and nothing here does."
            " #618 (C05): The corpus's one scoring-eligible row, grounded on the subject's own "
            "presence on the instrument. Admitted through a regional builder that names the "
            "holder; one instrument, one household credit. Admitted as "
            "`regional_property_holding` under disposition `admit_descriptive`, target dimension "
            "`regional_attachment`; the decision is recorded at LOG.md:2026-09-09:#618:regional- "
            "property-tie-from-joint-instrument."
        ),
    ),
    _feature(
        key="additional-support-raises-slot-confidence",
        register_id="C06",
        disposition=Disposition.merge_into_other,
        merged_into="confidence-and-recency-qualification",
        title="Corroborating records raising an existing slot's confidence",
        source_issue="#251",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.profile,
        lineage=(
            "specs/Issue-251-Unmapped-Claim-Matrix.md:additional support for existing slot",
            "mip_contracts.light_score.LightScoreFactor.confidence",
        ),
        input_projection="mip_contracts.role_projection.distinct_underlying_events",
        rationale=(
            "ADR-0021 open question 2, ruled here as a confidence question with a hard shape "
            "constraint: corroboration may raise confidence only across *distinct underlying "
            "events*, never across sources for one event. The six records make the risk "
            "concrete — three of them are press features supporting public_profile_prominence, "
            "so the naive reading of 'more support' is publicity volume wearing a confidence "
            "label, and two more are firm-attributed and prohibited entirely regardless. "
            "Eligible; not admitted."
        ),
        blocked_on=(
            "a measured relationship between corroboration and correctness, which needs "
            "adjudicated outcomes that do not exist",
        ),
    ),
    _feature(
        key="human-resolution-confers-eligibility",
        register_id="C07",
        disposition=Disposition.keep_closed,
        closure_kind=ClosureKind.structural_invariant,
        title="A human resolution conferring scoring eligibility",
        source_issue="#251",
        classification=FeatureClass.prohibited_from_scoring,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.evidence.EvidenceScoringEligibility.requires_human_resolution",),
        dedup_key=None,
        rationale=(
            "Recorded so it cannot be assumed: resolving a conflict and admitting a dimension "
            "are two different decisions and only the second is #259's. An operator who "
            "adjudicates run-275914543e34-c18 has established what the evidence says, not that "
            "the dimension may score."
        ),
    ),
    _feature(
        key="relationship-graph-edge",
        register_id="C08",
        disposition=Disposition.merge_into_other,
        merged_into="lineage-edge",
        title="Relationship-graph edges (28 corpus rows)",
        source_issue="#251",
        classification=FeatureClass.display_context_only,
        unit=ScoringUnit.none,
        lineage=("internal-evaluation/claim-matrix:relationship-graph edge",),
        dedup_key=None,
        rationale=(
            "Lineage, governance and affiliation edges are the dossier's connective tissue and "
            "the routing input for succession and introduction paths. They are not a quantity. "
            "An edge count is the organization-prestige and publicity-volume proxy under "
            "another name, and a shared institution is not a confirmed tie."
        ),
    ),
    _feature(
        key="narrative-audit-record",
        register_id="C09",
        disposition=Disposition.context_only,
        title="Narrative and audit-only records (15 corpus rows)",
        source_issue="#251",
        classification=FeatureClass.display_context_only,
        unit=ScoringUnit.none,
        lineage=("internal-evaluation/claim-matrix:narrative/audit only",),
        dedup_key=None,
        rationale=(
            "Retained for provenance and for the salesperson's reading. Nothing reads them, "
            "and their display carries §5's framing obligation: a thicker narrative block must "
            "not read as a stronger household."
        ),
    ),
    # --- #252: roles, governance, affiliations ------------------------------------------
    _feature(
        key="role-timeline",
        register_id="C10",
        disposition=Disposition.context_only,
        title="Per-organization role timeline",
        source_issue="#252",
        classification=FeatureClass.display_context_only,
        unit=ScoringUnit.profile,
        lineage=(
            "mip_contracts.roles.RoleRecordDetail",
            "mip_contracts.role_projection.role_timeline",
        ),
        input_projection="mip_contracts.role_projection.role_timeline",
        rationale=(
            "The timeline is the dossier surface #252 built and it is deliberately not a "
            "quantity: it returns entries and event keys, never a number. Forty of the 101 "
            "claims are career claims and 25 of them named exec_or_founder_role, which is one "
            "slot — the corpus's clearest instance of #259's 'many roles describing one "
            "career'."
        ),
    ),
    _feature(
        key="exec-or-founder-role-slot",
        register_id="C11",
        disposition=Disposition.keep_canonical,
        target_dimension="capacity",
        dedup_group="capacity.career",
        title="exec_or_founder_role, the existing canonical slot",
        source_issue="#252",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=("mip_contracts.slots.SLOT_SPECS:exec_or_founder_role",),
        input_projection="mip_contracts.role_projection.distinct_underlying_events",
        rationale=(
            "Already in the frozen inventory, already resolved by a fact, unchanged by #252. "
            "It is listed so the registry states the one thing that must stay true of it: it "
            "is singleton, and a second, third or twenty-fifth executive role record adds "
            "nothing to it. Nothing about this row is new and nothing about it is admitted "
            "here — it is the surface the other role candidates must not become a second copy "
            "of."
        ),
    ),
    _feature(
        key="governance-portfolio-breadth",
        register_id="C12",
        disposition=Disposition.trial_under_622,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.governance.GOVERNANCE_BREADTH",
        measurement_key="governance_breadth",
        target_dimension="member_relationships",
        secondary_dimensions=("regional_attachment",),
        dedup_group="relationships.governance",
        rollback_criterion=(
            "breadth ranks with the number of published mentions rather than with distinct organizations, or an event already credited to C05 or C22 is counted again"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:governance-portfolio-breadth",
        title="Board and advisory portfolio breadth",
        source_issue="#252",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.profile,
        lineage=(
            "mip_contracts.roles.GOVERNANCE_SUBTYPES",
            "mip_contracts.role_projection.organizations",
        ),
        input_projection="mip_contracts.role_projection.organizations",
        rationale=(
            "#252 §8 item 2 asks whether governance gets its own summary dimension. No "
            "governance row meets ADR-0021 §1's bar for a new canonical slot, so the honest "
            "class is a bounded derived feature and the honest state is unadmitted. The "
            "correlation risk is the named one: twelve portfolio board seats in a single "
            "sentence describe one investing job, and thirteen of the 101 claims are "
            "governance rows of which ten are graph edges. If it is ever admitted it must be "
            "capped and saturating, counted by distinct organization and distinct event, and "
            "carry no prestige weighting of any kind."
            " #618 (C12): Distinct-organization breadth with no prestige term is plausible and "
            "unmeasured, so it is registered for a trial rather than admitted; events already "
            "credited to C05 or C22 are excluded. Registered as trial-eligible as "
            "`governance_breadth` under disposition `trial_under_622`, target dimension "
            "`member_relationships`; the decision is recorded at "
            "LOG.md:2026-09-09:#618:governance-portfolio-breadth."
        ),
        blocked_on=(
            "#622 trial",
            "a measured relationship between governance breadth and membership fit, which "
            "needs outcome labels that do not exist",
        ),
    ),
    _feature(
        key="role-tenure-longevity",
        register_id="C13",
        disposition=Disposition.trial_under_622,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.roles.ROLE_TENURE_YEARS",
        measurement_key="role_tenure_years",
        target_dimension="use_case_fit",
        dedup_group="use_case_fit.tenure",
        rollback_criterion=(
            "tenure rank correlates with age rank above the #622 threshold, in which case the incumbent scoring shape is kept and the measurement stays descriptive"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:role-tenure-longevity",
        title="Role tenure or longevity as a derived value",
        source_issue="#252",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.profile,
        lineage=(
            "mip_contracts.roles.RoleRecordDetail.start_date",
            "mip_contracts.roles.DatePrecision",
        ),
        input_projection="mip_contracts.role_projection.preferred_detail",
        rationale=(
            "Tenure is the most defensible derived quantity in the role layer — it is about "
            "one relationship rather than about how many were reported — and it is also the "
            "closest thing in that layer to an age proxy, because a long career and an older "
            "person are the same measurement made twice. Unadmitted, and any admission must "
            "show the tenure/age correlation on a real cohort and cap the feature well below "
            "any level at which it could rank by seniority."
            " #618 (C13): Tenure is a real signal and an age proxy at the same time. Trial-only, "
            "with a stop rule on the tenure/age rank correlation. Registered as trial-eligible as "
            "`role_tenure_years` under disposition `trial_under_622`, target dimension "
            "`use_case_fit`; the decision is recorded at LOG.md:2026-09-09:#618:role-tenure- "
            "longevity."
        ),
        proxy_inputs=("age",),
        blocked_on=(
            "#622 trial",
            "a cohort on which the tenure/age correlation can be measured; the corpus dates "
            "only a minority of role intervals and two households have none",
        ),
    ),
    _feature(
        key="award-fellowship-prominence",
        register_id="C14",
        disposition=Disposition.context_only,
        title="Awards and fellowships read as prominence",
        source_issue="#252",
        classification=FeatureClass.display_context_only,
        unit=ScoringUnit.profile,
        lineage=(
            "mip_contracts.roles.RoleRecordSubtype.award_or_recognition",
            "mip_contracts.roles.RoleRecordSubtype.fellowship",
        ),
        input_projection="mip_contracts.role_projection.role_timeline",
        rationale=(
            "#252 §8 item 3 asks whether an award indicates prominence, affiliation, or "
            "narrative context. Recognition is conferred by institutions that publish, so "
            "reading it as prominence measures publication and confers organization prestige "
            "in one step. Display-only until someone can show the three readings apart on real "
            "data; the taxonomy keeps the two subtypes separate so nothing has to be "
            "un-merged first."
        ),
    ),
    _feature(
        key="institutional-membership-affinity",
        register_id="C15",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.affiliation.CLUB_AFFILIATION_BREADTH",
        measurement_key="club_affiliation_breadth",
        target_dimension="use_case_fit",
        dedup_group="use_case_fit.affiliation",
        rollback_criterion=(
            "absence of a club affiliation lowers a household's use-case fit, or the cap of three distinct organizations is exceeded"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:institutional-membership-affinity",
        title="Institutional and club membership as affinity",
        source_issue="#252",
        classification=FeatureClass.boost_only_affinity_signal,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=(
            "mip_contracts.roles.RoleRecordSubtype.institutional_membership",
            "mip_contracts.slots.SLOT_SPECS:club_or_membership_affiliation",
        ),
        input_projection="mip_contracts.role_projection.distinct_underlying_events",
        rationale=(
            "Nine of the 101 claims name club_or_membership_affiliation, the existing affinity "
            "slot. Affinity is the one family where a discovery is legitimately informative "
            "and its absence is not: a household that belongs to no discoverable club may "
            "simply belong to no club that publishes a roster. Boost-only, absence never "
            "penalizes — which is what the slot's ABSENT/UNKNOWN distinction already encodes. "
            "Not admitted: the club roster itself is a publication surface and the "
            "researchability sensitivity has not been measured on a second cohort."
            " #618 (C15): Boost-only breadth over distinct organizations, capped at three, absence "
            "neutral. The slot carries confidence; the measurement carries value. Admitted as "
            "`club_affiliation_breadth` under disposition `admit_descriptive`, target dimension "
            "`use_case_fit`; the decision is recorded at LOG.md:2026-09-09:#618:institutional- "
            "membership-affinity."
        ),
    ),
    _feature(
        key="career-transition-milestone",
        register_id="C16",
        disposition=Disposition.trial_under_622,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.readiness.DATED_CAREER_TRANSITION",
        measurement_key="dated_career_transition",
        target_dimension="buying_readiness",
        dedup_group="readiness.milestone",
        rollback_criterion=(
            "an undated transition produces a value rather than unavailable, or a transition older than 24 months contributes to readiness"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:career-transition-milestone",
        title="Career transitions as a recent life milestone",
        source_issue="#252",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.profile,
        lineage=(
            "mip_contracts.roles.RoleRecordSubtype.career_transition",
            "mip_contracts.slots.SLOT_SPECS:recent_life_milestone",
        ),
        input_projection="mip_contracts.role_projection.role_timeline",
        blocked_on=("#622 trial",),
        rationale=(
            "Eight corpus rows are career milestones and four of them are narrative-only. A "
            "transition is a dated event and therefore looks admissible, but 'recent' is a "
            "recency measurement over a press corpus, and a household whose transitions were "
            "never covered reads as static rather than as unresearched. Display-only."
            " #618 (C16): Only a dated transition says anything about readiness; undated is "
            "unavailable rather than absent. Registered for a trial, deduplicated against the "
            "milestone slot. Registered as trial-eligible as `dated_career_transition` under "
            "disposition `trial_under_622`, target dimension `buying_readiness`; the decision is "
            "recorded at LOG.md:2026-09-09:#618:career-transition-milestone."
        ),
    ),
    # --- #253: financial amounts ---------------------------------------------------------
    _feature(
        key="personal-capacity-indicator",
        register_id="C17",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.capacity.PERSONAL_CAPACITY_ESTIMATE",
        measurement_key="personal_capacity_estimate",
        target_dimension="capacity",
        dedup_group="capacity.personal",
        rollback_criterion=(
            "a company-, fund- or relative-attributed event reaches the personal estimate, or one underlying event credits both this row and C18 or C21"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:personal-capacity-indicator",
        title="Personally bridged ownership or exit proceeds",
        source_issue="#253",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.profile,
        lineage=(
            "mip_contracts.financial.FinancialRecordDetail.personal_bridge_supported",
            "mip_contracts.financial_projection.may_be_considered_for_personal_capacity",
            "mip_contracts.slots.SLOT_SPECS:capacity_band",
        ),
        input_projection="mip_contracts.financial_projection.may_be_considered_for_personal_capacity",
        rationale=(
            "The only financial shape ADR-0022 §7 leaves eligible: primary_person attribution "
            "*and* a source-stated personal bridge *and* no suppressing qualifier. #253 "
            "deliberately shipped no combination rule, and #259 does not write one: whether "
            "two independent personal indicators may combine is the correlation question, and "
            "on this corpus the personally bridged rows are too few and too concentrated to "
            "answer it. Unadmitted."
            " #618 (C17): The subject's own capacity evidence, banded, with a liquidity-event "
            "count capped at three. A company-, fund- or relative-attributed event never enters "
            "it. Admitted as `personal_capacity_estimate` under disposition `admit_descriptive`, "
            "target dimension `capacity`; the decision is recorded at "
            "LOG.md:2026-09-09:#618:personal-capacity-indicator."
        ),
    ),
    _feature(
        key="liquidity-event-slot",
        register_id="C18",
        disposition=Disposition.keep_canonical,
        target_dimension="capacity",
        dedup_group="capacity.personal",
        title="liquidity_event, the existing canonical slot",
        source_issue="#253",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=("mip_contracts.slots.SLOT_SPECS:liquidity_event",),
        input_projection="mip_contracts.financial_projection.distinct_financial_events",
        rationale=(
            "Existing, singleton, fact-resolved, unchanged. Eight corpus claims named it and "
            "two of the six 'additional support' rows support it from firm attribution, which "
            "ADR-0022 §7 bars entirely — so the corroboration those two rows offer may not "
            "reach it by any route. Listed to fix that boundary in writing."
        ),
    ),
    _feature(
        key="entity-scale-as-capacity",
        register_id="C19",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.capacity.AFFILIATED_ENTITY_SCALE",
        measurement_key="affiliated_entity_scale",
        target_dimension="capacity",
        dedup_group="capacity.entity",
        evaluation_ref="#622:affiliated_entity_scale",
        rollback_criterion=(
            "the company-attributed value carries a non-zero capacity weight outside a #622 trial, or is merged into personal_capacity_estimate"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:entity-scale-as-capacity",
        title="Firm, fund or foundation scale as personal capacity",
        source_issue="#253",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.none,
        lineage=(
            "mip_contracts.financial.ENTITY_SCALE_AMOUNT_KINDS",
            "mip_contracts.financial_projection.PROHIBITED_ENTIRELY",
        ),
        dedup_key=None,
        proxy_inputs=("organization_prestige",),
        rationale=(
            "ADR-0022 §7 bars firm, fund and foundation outright rather than gating them, and "
            "#253 implemented the bar as the absence of a code path rather than a branch. A "
            "$640M fund close led by a spouse and a $4.2M family foundation corpus are real "
            "events and neither is anyone's money."
            " #618 (C19): Entity scale is not personal capacity. Admitted only as company- "
            "attributed context at zero capacity weight, never merged into the personal estimate, "
            "with the capacity proxy lane left to a #622 trial. Admitted as "
            "`affiliated_entity_scale` under disposition `admit_descriptive`, target dimension "
            "`capacity`; the decision is recorded at LOG.md:2026-09-09:#618:entity-scale-as- "
            "capacity."
        ),
    ),
    _feature(
        key="philanthropic-capacity-from-donor-band",
        register_id="C20",
        disposition=Disposition.keep_canonical,
        target_dimension="capacity",
        dedup_group="capacity.philanthropy",
        title="philanthropic_capacity from a stated donor band",
        source_issue="#253",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=(
            "mip_contracts.financial.FinancialRecordSubtype.donor_band",
            "mip_contracts.slots.SLOT_SPECS:philanthropic_capacity",
        ),
        input_projection="mip_contracts.financial_projection.stated_amounts",
        rationale=(
            "Existing slot, eight corpus claims. The rail that matters is the one #253 built "
            "into StatedAmount: a band renders as a band, an open band keeps its open side "
            "open, and there is no midpoint accessor to average toward. A donor tier is a "
            "publication artifact of the receiving charity, so its absence is emphatically "
            "UNKNOWN."
        ),
    ),
    _feature(
        key="property-assessed-value-as-capacity",
        register_id="C21",
        disposition=Disposition.admit_provisional_heuristic,
        admission=AdmissionState.admitted,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.capacity.OWNED_PROPERTY_ASSESSED_VALUE",
        measurement_key="owned_property_assessed_value",
        target_dimension="capacity",
        dedup_group="capacity.personal",
        rollback_criterion=(
            "an assessed value is used where neither the subject nor the household is a named holder on the title, or one parcel credits capacity twice"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:property-assessed-value-as-capacity",
        title="An assessed property valuation read as personal capacity",
        source_issue="#253",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.financial.FinancialRecordSubtype.property_assessed_value",),
        dedup_key=None,
        rationale=(
            "An assessment roll states what a municipality thinks a parcel is worth, not what "
            "its owner is worth, and the corpus's own instance (run-d5e43c4b38b9-c2) shares an "
            "underlying event key with the residence tie — so admitting it would both invent a "
            "capacity figure and double-count one parcel. The tie is the signal; the valuation "
            "is context beside it."
            " #618 (C21): Assessed value is admissible where the subject or household is named on "
            "the title. Provisional because the shape is a heuristic, not because the ownership "
            "test is. Admitted as `owned_property_assessed_value` under disposition "
            "`admit_provisional_heuristic`, target dimension `capacity`; the decision is recorded "
            "at LOG.md:2026-09-09:#618:property-assessed-value-as-capacity."
        ),
    ),
    # --- #254: regional ties -------------------------------------------------------------
    _feature(
        key="regional-embeddedness-breadth",
        register_id="C22",
        disposition=Disposition.admit_provisional_heuristic,
        admission=AdmissionState.admitted,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.regional.REGIONAL_EMBEDDEDNESS",
        measurement_key="regional_embeddedness",
        target_dimension="regional_attachment",
        dedup_group="regional.embeddedness",
        rollback_criterion=(
            "a relative-attributed event enters the subject's embeddedness count, or the saturating cap #601 supplies is exceeded"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:regional-embeddedness-breadth",
        title="regional_embeddedness, the named-but-unbuilt breadth feature",
        source_issue="#254",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.household,
        lineage=(
            "mip_contracts.regional_projection.REGIONAL_EMBEDDEDNESS_FEATURE",
            "mip_contracts.regional_projection.embeddedness_events",
        ),
        input_projection="mip_contracts.regional_projection.embeddedness_events",
        rationale=(
            "#254 kept regional_property_tie narrowly literal and named the breadth feature "
            "without building it; nothing computes it and its input returns event keys rather "
            "than a number. It is the most plausible admission candidate in the whole corpus "
            "because the club's question genuinely is regional. It is unadmitted because the "
            "measured ablation over five households shows the feature's rank effect is "
            "carried entirely by which households had in-region evidence found, and n=5 "
            "cannot separate that from the thing it is meant to measure."
            " #618 (C22): Distinct in-target events, saturating, with the cap from #601's "
            "provisional table; family-attributed events are C23's, not this row's. Admitted as "
            "`regional_embeddedness` under disposition `admit_provisional_heuristic`, target "
            "dimension `regional_attachment`; the decision is recorded at "
            "LOG.md:2026-09-09:#618:regional-embeddedness-breadth."
        ),
    ),
    _feature(
        key="family-regional-embeddedness",
        register_id="C23",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.family.FAMILY_REGIONAL_CONTEXT",
        measurement_key="family_regional_context",
        target_dimension="regional_attachment",
        dedup_group="regional.family",
        evaluation_ref="#622:family_regional_context",
        rollback_criterion=(
            "the relative-attributed measurement carries a non-zero regional weight outside a #622 trial, or a family record enters household_feature_records"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:family-regional-embeddedness",
        title="A relative's regional evidence as household embeddedness",
        source_issue="#254",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.household,
        lineage=(
            "mip_contracts.regional_projection.FAMILY_EMBEDDEDNESS_PROXY_REVIEW_CLEARED",
            "mip_contracts.regional_projection.family_regional_records",
            "internal-evaluation/family-ablation",
        ),
        input_projection="mip_contracts.regional_projection.household_feature_records",
        proxy_inputs=("extended_family_assets",),
        rationale=(
            "ADR-0022 OP4 sent this here rather than letting it be inherited, and #254 "
            "delivered the ablation to rule on. The ablation refuses it: over a small evaluation "
            "cohort, admitting family regional embeddedness moved one household sharply up the "
            "rank purely on its relatives' property and board seats, displacing others. The "
            "feature's entire measured effect is to promote a household on evidence about "
            "people who are not the subject, which is the definition of the inherited-wealth "
            "proxy ADR-0022 §7 flagged. FAMILY_EMBEDDEDNESS_PROXY_REVIEW_CLEARED stays False. "
            "The records stay stored, displayable, and labelled as the parents'."
            " #618 (C23): Family regional evidence is real context and is not the subject's tie. "
            "Admitted under a relative attribution at zero weight, in its own dedup group, and "
            "never inside `household_feature_records`. Admitted as `family_regional_context` "
            "under disposition `admit_descriptive`, target dimension `regional_attachment`; the "
            "decision is recorded at LOG.md:2026-09-09:#618:family-regional-embeddedness."
        ),
    ),
    _feature(
        key="second-home-owner-slot",
        register_id="C24",
        disposition=Disposition.keep_canonical,
        target_dimension="regional_attachment",
        dedup_group="regional.property",
        title="second_home_owner, the existing canonical slot",
        source_issue="#254",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=(
            "mip_contracts.slots.SLOT_SPECS:second_home_owner",
            "mip_contracts.regional_projection.SLOT_CANDIDACY",
        ),
        input_projection="mip_contracts.regional_projection.candidate_slot_for_tie",
        rationale=(
            "Existing intent-family slot, unchanged. #254's SLOT_CANDIDACY sets are pairwise "
            "disjoint, which is what keeps one regional tie from being a candidate for two "
            "slots: a parcel record never implies a second home and a second home never "
            "implies a parcel. That disjointness is the 'one canonical projection per "
            "underlying dimension' rule already enforced in code for this domain."
        ),
    ),
    _feature(
        key="relocation-signal-slot",
        register_id="C25",
        disposition=Disposition.keep_canonical,
        target_dimension="buying_readiness",
        dedup_group="readiness.move",
        title="relocation_signal, the existing canonical slot",
        source_issue="#254",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=("mip_contracts.slots.SLOT_SPECS:relocation_signal",),
        input_projection="mip_contracts.regional_projection.candidate_slot_for_tie",
        rationale=(
            "Existing intent-family slot, unchanged, and candidacy already requires the source "
            "to date the beginning of a residence — a residence nobody dated is a residence and "
            "not a move."
        ),
    ),
    _feature(
        key="regional-tie-region-count",
        register_id="C26",
        disposition=Disposition.keep_closed,
        closure_kind=ClosureKind.factual_error,
        title="Number of distinct regions a household touches",
        source_issue="#254",
        classification=FeatureClass.prohibited_from_scoring,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.regional_projection.regions",),
        dedup_key=None,
        proxy_inputs=("public_profile_volume",),
        rationale=(
            "Touching many regions measures how geographically dispersed a person's published "
            "footprint is, and the club's question is about one region. An out-of-state company and "
            "a New York residence are real regional evidence and they are not Highlands "
            "affinity; counting them would reward the dispersion rather than the tie."
        ),
    ),
    # --- #255 / ADR-0022: family and relatives -------------------------------------------
    _feature(
        key="spouse-affinity-evidence",
        register_id="C27",
        disposition=Disposition.trial_under_622,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.family.PARTNER_AFFINITY",
        measurement_key="partner_affinity",
        target_dimension="use_case_fit",
        dedup_group="use_case_fit.partner",
        rollback_criterion=(
            "a non-profiled partner's affinity is weighted at or above a profiled adult's, or a partner event resolves the member_social_tie slot"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:spouse-affinity-evidence",
        title="A non-profiled partner's affinity evidence",
        source_issue="#255",
        classification=FeatureClass.boost_only_affinity_signal,
        unit=ScoringUnit.household,
        lineage=(
            "mip_contracts.evidence.EvidenceSubjectAttribution.spouse",
            "mip_contracts.regional_projection.SPOUSE_HOUSEHOLD_FIT_ADMITTED_BY_259",
            "internal-evaluation/claim-matrix:run-ee50a597a09c-c25",
        ),
        input_projection="mip_contracts.financial_projection.distinct_financial_events",
        blocked_on=(
            "#622 trial",
            "a #616 spouse-attribution producer for non-profiled partners",
        ),
        rationale=(
            "ADR-0022 §7 leaves spouse eligible for affinity and household fit only, never "
            "capacity, liquidity or property. #283 narrowed the question rather than answering "
            "it: a *profiled* second adult's affinity is their own profile's primary_person "
            "evidence reaching the household through the monotone projection, so the spouse "
            "attribution now describes a partner with no first-party or operator basis. "
            "Boost-only if ever admitted, capped below any profiled adult's own contribution, "
            "and absence never penalizing. Unadmitted: one corpus row is not a calibration, and "
            "admitting a non-profiled partner's evidence would make the household's value "
            "depend on a person the club has chosen not to profile. The refusal is held in "
            "code as regional_projection.SPOUSE_HOUSEHOLD_FIT_ADMITTED_BY_259 (issue #306); "
            "financial_projection states the same §7 row's permanent half, which has no gate."
            " #618 (C27): A non-profiled partner's affinity may say something about household fit "
            "and has never been measured. Trial-only, capped below any profiled adult, and it "
            "needs #616's spouse-attribution producer. Registered as trial-eligible as "
            "`partner_affinity` under disposition `trial_under_622`, target dimension "
            "`use_case_fit`; the decision is recorded at LOG.md:2026-09-09:#618:spouse-affinity- "
            "evidence."
        ),
    ),
    _feature(
        key="relative-capacity-evidence",
        register_id="C28",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.family.FAMILY_RESOURCE_CONTEXT",
        measurement_key="family_resource_context",
        target_dimension="capacity",
        secondary_dimensions=("use_case_fit",),
        dedup_group="capacity.family",
        evaluation_ref="#622:family_resource_context",
        rollback_criterion=(
            "a relative's band is summed into, or transferred onto, the subject's capacity, or the capacity weight becomes non-zero outside a #622 trial"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:relative-capacity-evidence",
        title="A parent's or adult child's assets as household capacity",
        source_issue="#255",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.none,
        lineage=(
            "mip_contracts.evidence.EvidenceSubjectAttribution.parent",
            "mip_contracts.evidence.EvidenceSubjectAttribution.adult_child",
            "mip_contracts.financial_projection.PROHIBITED_FROM_CAPACITY",
        ),
        dedup_key=None,
        proxy_inputs=("extended_family_assets",),
        rationale=(
            "ADR-0022 §7 prohibits parent and adult_child from capacity in every form, and "
            "#253 enforces it on two independent axes plus a table CHECK. Seven corpus rows "
            "are exactly this shape."
            " #618 (C28): A relative's resources are context for membership fit and are never the "
            "subject's capacity. Banded, never summed, relative-attributed, zero capacity weight, "
            "its own dedup group. Admitted as `family_resource_context` under disposition "
            "`admit_descriptive`, target dimension `capacity`; the decision is recorded at "
            "LOG.md:2026-09-09:#618:relative-capacity-evidence."
        ),
    ),
    _feature(
        key="lineage-edge",
        register_id="C29",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.family.LINEAGE_SUCCESSION_RELEVANCE",
        measurement_key="lineage_succession_relevance",
        target_dimension="member_relationships",
        secondary_dimensions=("use_case_fit",),
        dedup_group="relationships.lineage",
        rollback_criterion=(
            "a superseded or unconfirmed edge is counted, a research duplicate of a first-party edge is counted twice, or the cap of two is exceeded"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:lineage-edge",
        title="Lineage edges and succession routing",
        source_issue="#255",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.evidence.EvidenceSubjectAttribution.parent",),
        dedup_key=None,
        rationale=(
            "The edge itself — who someone's parents or adult children are — is admissible "
            "lineage context under ADR-0015 §2 and routes succession and next-generation work. "
            "It says nothing about capacity and is not counted."
            " #618 (C29): Live confirmed or probable parent/child/child-in-law edges, counted to a "
            "cap of two plus presence. A first-party edge outranks a research duplicate; "
            "superseded edges are excluded. Admitted as `lineage_succession_relevance` under "
            "disposition `admit_descriptive`, target dimension `member_relationships`; the "
            "decision is recorded at LOG.md:2026-09-09:#618:lineage-edge."
        ),
    ),
    _feature(
        key="age-or-life-stage-band",
        register_id="C30",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.life_stage.LIFE_STAGE_CONTEXT",
        measurement_key="life_stage_context",
        target_dimension="use_case_fit",
        secondary_dimensions=("buying_readiness",),
        dedup_group="life_stage.age",
        evaluation_ref="#622:life_stage_context",
        rollback_criterion=(
            "a band value or an age threshold appears in any builder, an age cliff or age penalty appears in any weight, or conflicting statements produce a value"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:age-or-life-stage-band",
        title="Age, or a band derived from an age statement",
        source_issue="#255",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.none,
        lineage=(
            "internal-evaluation/claim-matrix:run-ad788c21c58c-c16",
            "internal-evaluation/claim-matrix:run-275914543e34-c24",
        ),
        dedup_key=None,
        proxy_inputs=("age",),
        rationale=(
            "ADR-0020 §2.1 bars exact age as a direct numerical feature and bars any age cliff "
            "or penalty; ADR-0020 OP4 ruled Option B, so no band is derived in Phase 8 at all. "
            "An age is a statement about a moment and it ages. Nothing to admit and nothing to "
            "calibrate."
            " #618 (C30): Life stage as a float of years with an interval and an as-of date, from "
            "a verified birth date, else a dated age statement, else the operator band's width. "
            "No band value and no threshold in any builder. Admitted as `life_stage_context` "
            "under disposition `admit_descriptive`, target dimension `use_case_fit`; the decision "
            "is recorded at LOG.md:2026-09-09:#618:age-or-life-stage-band."
        ),
    ),
    _feature(
        key="household-has-children-slot",
        register_id="C31",
        disposition=Disposition.keep_canonical,
        target_dimension="use_case_fit",
        title="household_has_children, the existing canonical slot",
        source_issue="#255",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.household,
        lineage=("mip_contracts.slots.SLOT_SPECS:household_has_children",),
        input_projection=None,
        rationale=(
            "Existing life-stage slot, resolved by a family-shape statement about the household "
            "itself, unchanged by any of #251–#258. Listed because seven corpus claims named "
            "it and because the boundary must stay stated: it is a household-shape fact, not a "
            "per-child record; minor detail arrives through club-internal data rather than web "
            "research (ADR-0015 §6, an engineering note since ADR-0026 §3.5)."
        ),
    ),
    # --- #256: education -----------------------------------------------------------------
    _feature(
        key="education-attendance-record",
        register_id="C32",
        disposition=Disposition.admit_descriptive,
        admission=AdmissionState.admitted,
        status=FeatureStatus.descriptive.value,
        builder_id="mip_features.education.EDUCATION_ATTENDANCE",
        measurement_key="education_attendance",
        target_dimension="use_case_fit",
        dedup_group="use_case_fit.education",
        rollback_criterion=(
            "anything is derived from an institution's name, or one institution is counted more than once for one profile across attendance records"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:education-attendance-record",
        title="Anchored education attendance",
        source_issue="#256",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.profile,
        lineage=(
            "mip_contracts.education.EducationRecordDetail",
            "mip_contracts.education_projection.attendance_phrase",
        ),
        input_projection="mip_contracts.education_projection.institutions",
        rationale=(
            "#256 is spec-bound non-scoring with no exceptions and #259's posture is to keep "
            "education display-only until measured. Nothing here reopens it. The projection "
            "returns institution keys rather than a count for the same reason every other "
            "projection does, and the coverage machinery #256 shipped is what a future "
            "measurement would read."
            " #618 (C32): Attendance as institution keys, degree levels and years, per profile. "
            "Nothing is derived from an institution's name; one institution is counted once per "
            "profile. Admitted as `education_attendance` under disposition `admit_descriptive`, "
            "target dimension `use_case_fit`; the decision is recorded at "
            "LOG.md:2026-09-09:#618:education-attendance-record."
        ),
    ),
    _feature(
        key="school-prestige",
        register_id="C33",
        disposition=Disposition.trial_under_622,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.education.INSTITUTION_CHARACTERISTICS",
        measurement_key="institution_characteristics",
        target_dimension="use_case_fit",
        dedup_group="use_case_fit.institution",
        rollback_criterion=(
            "a characteristic is produced for an institution absent from the loaded table, or a ranking, tier or selectivity value is derived from a name"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:school-prestige",
        title="Institution prestige, selectivity or ranking",
        source_issue="#256",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.education.normalize_institution_key",),
        dedup_key=None,
        proxy_inputs=("school_prestige",),
        blocked_on=(
            "#622 trial",
            "a sourced institution-characteristics table with a per-row source URL "
            "and as-of year; the table ships empty and nothing is derived from a name",
        ),
        rationale=(
            "Named for prohibition by #259 and already barred by #256's Ground Rule 8. Two "
            "harms compound: prestige is a socio-economic proxy in its own right, and "
            "education is discoverable mainly for people whose employers publish bios, so a "
            "prestige feature would score published bios twice."
            " #618 (C33): Prestige is testable only through a sourced characteristics table with a "
            "per-row source URL and as-of year. The table ships empty, so the measurement is "
            "unavailable, and the row is trial-only. Registered as trial-eligible as "
            "`institution_characteristics` under disposition `trial_under_622`, target dimension "
            "`use_case_fit`; the decision is recorded at LOG.md:2026-09-09:#618:school-prestige."
        ),
    ),
    _feature(
        key="education-overlap-with-members",
        register_id="C34",
        disposition=Disposition.admit_provisional_heuristic,
        admission=AdmissionState.admitted,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.education.POSSIBLE_PATH_SCHOOL_OVERLAP",
        measurement_key="possible_path_school_overlap",
        target_dimension="member_relationships",
        dedup_group="relationships.pair",
        rollback_criterion=(
            "an overlap resolves the member_social_tie slot, an overlap without an interval intersection is credited, or one member pair is credited twice"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:education-overlap-with-members",
        title="Shared school with a member as a connection path",
        source_issue="#256",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.education_projection.institutions",),
        dedup_key=None,
        rationale=(
            "A frozen invariant, not a calibration result: same college, employer, board or "
            "club is not a confirmed social tie and must not resolve member_social_tie without "
            "independent direct evidence or operator confirmation. Overlap is a lead for a "
            "human, displayed as a possibility."
            " #618 (C34): Interval-overlapping school co-attendance with a member is a possible "
            "path and never a confirmed tie. Boost-only, one credit per member pair. Admitted as "
            "`possible_path_school_overlap` under disposition `admit_provisional_heuristic`, "
            "target dimension `member_relationships`; the decision is recorded at "
            "LOG.md:2026-09-09:#618:education-overlap-with-members."
        ),
    ),
    # --- #257 / #261: connection paths ---------------------------------------------------
    _feature(
        key="generalized-connection-path",
        register_id="C35",
        disposition=Disposition.admit_provisional_heuristic,
        admission=AdmissionState.admitted,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.paths.GENERALIZED_CONNECTION_PATH",
        measurement_key="generalized_connection_path",
        target_dimension="member_relationships",
        dedup_group="relationships.pair",
        rollback_criterion=(
            "a path deeper than one hop is credited, a common-organization path escapes #257's dilution, or a path resolves the member_social_tie slot"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:generalized-connection-path",
        title="Generalized possible-connection paths",
        source_issue="#257",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.slots.SLOT_SPECS:member_social_tie",),
        dedup_key=None,
        rationale=(
            "Display-only until at least two concrete overlap types are live and measured. The "
            "correlation risk #259 names is that school, employer, board and club paths "
            "describe one social network, so a path count would count that network several "
            "times; and #260's binding rule is that a shared institution is a possibility for "
            "a human to check, not a relationship."
            " #618 (C35): The same builder over the organization types #257 supplies, depth 1, "
            "with #257's common-organization dilution. Pair-level dedup across school, employer, "
            "board and club. Admitted as `generalized_connection_path` under disposition "
            "`admit_provisional_heuristic`, target dimension `member_relationships`; the decision "
            "is recorded at LOG.md:2026-09-09:#618:generalized-connection-path."
        ),
        blocked_on=(
            "live via #257: school plus employer, commercial board, nonprofit board, "
            "club or membership, nonprofit affiliation, investment, and civic paths",
        ),
    ),
    _feature(
        key="member-social-tie-slot",
        register_id="C36",
        disposition=Disposition.keep_canonical,
        target_dimension="member_relationships",
        dedup_group="relationships.confirmed",
        title="member_social_tie, the existing canonical slot",
        source_issue="#257",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.household,
        lineage=("mip_contracts.slots.SLOT_SPECS:member_social_tie",),
        input_projection=None,
        rationale=(
            "Existing affinity slot, unchanged, and listed to state what may never resolve it: "
            "an institutional overlap. It takes independent direct evidence or an operator's "
            "confirmation, and no candidate in this registry may reach it."
        ),
    ),
    # --- public profile ------------------------------------------------------------------
    _feature(
        key="public-profile-prominence-slot",
        register_id="C37",
        disposition=Disposition.keep_canonical,
        target_dimension="use_case_fit",
        title="public_profile_prominence, the existing canonical slot",
        source_issue="#251",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.profile_projected_to_household,
        lineage=("mip_contracts.slots.SLOT_SPECS:public_profile_prominence",),
        input_projection=None,
        rationale=(
            "Existing, lowest-weighted affinity slot, unchanged. Its own docstring already "
            "warns that low visibility is UNKNOWN and never negative. Three of the six "
            "'additional support' records support it and all three are press features, so the "
            "one rule this registry adds is that corroboration may not raise its confidence "
            "from additional coverage of the same underlying event."
        ),
    ),
    _feature(
        key="press-coverage-volume",
        register_id="C38",
        disposition=Disposition.keep_closed,
        closure_kind=ClosureKind.factual_error,
        title="Volume of press coverage as prominence",
        source_issue="#251",
        classification=FeatureClass.prohibited_from_scoring,
        unit=ScoringUnit.none,
        lineage=("internal-evaluation/claim-matrix:Public-profile evidence",),
        dedup_key=None,
        proxy_inputs=("public_profile_volume", "researchability"),
        rationale=(
            "Measured on the corpus and refused. Households range from 0.50 to 1.08 distinct "
            "source URLs per distinct underlying event, and ranking the cohort by source "
            "volume rather than by distinct events changes which household comes first — so a "
            "coverage-volume feature demonstrably reorders on editorial attention. Some "
            "wealthy households are simply less researchable, which is why the existing "
            "prominence slot already reads low visibility as UNKNOWN."
        ),
    ),
    # --- #283: co-primary profiles --------------------------------------------------------
    _feature(
        key="both-strong-bonus",
        register_id="C39",
        disposition=Disposition.trial_under_622,
        status=FeatureStatus.provisional_heuristic.value,
        builder_id="mip_features.household.BOTH_STRONG_BONUS",
        measurement_key="both_strong_bonus",
        target_dimension="capacity",
        dedup_group="capacity.household",
        rollback_criterion=(
            "the bonus breaks the ADR-0023 monotone household roll-up, or absence of a second strong profile lowers a household's value"
        ),
        admission_decision_ref="LOG.md:2026-09-09:#618:both-strong-bonus",
        title="The both-strong bonus for two strong profiles",
        source_issue="#283",
        classification=FeatureClass.bounded_derived_feature,
        unit=ScoringUnit.household,
        lineage=(
            "mip_contracts.person_profile.HouseholdProjection.both_strong_bonus_applied",
            "mip_contracts.profile_projection.project_household",
        ),
        input_projection="mip_contracts.profile_projection.project_household",
        rationale=(
            "ADR-0023 §4 states it as an explicit bonus admitted only by #259 and never an "
            "emergent artifact of summation; #283 built it and left it always False. It is the "
            "one place in the model where two profiles combine rather than max, so its absence "
            "must be zero rather than a penalty or it breaks the monotone invariant. Two "
            "unresolved risks keep it unadmitted: it makes two-public-footprint households "
            "legible in a way one-earner households are not, which is a researchability and "
            "plausibly a protected-class proxy; and no cohort exists on which 'strong' could "
            "be defined per profile without inventing a threshold."
            " #618 (C39): A household bonus for two strong profiles is bounded and absent-is-zero, "
            "and it needs the #596 validator flip; registered as trial-eligible, opened by #622. "
            "Registered as trial-eligible as `both_strong_bonus` under disposition "
            "`trial_under_622`, target dimension `capacity`; the decision is recorded at "
            "LOG.md:2026-09-09:#618:both-strong-bonus."
        ),
        blocked_on=(
            "#622 trial",
            "a cohort with enough two-profile households to define 'strong' per profile from "
            "data rather than by assumption",
            "a measured check that one-profile households are not systematically displaced",
        ),
    ),
    _feature(
        key="profile-count",
        register_id="C40",
        disposition=Disposition.keep_closed,
        closure_kind=ClosureKind.structural_invariant,
        title="Number of profiled adults in a household",
        source_issue="#283",
        classification=FeatureClass.prohibited_from_scoring,
        unit=ScoringUnit.none,
        lineage=("mip_contracts.person_profile.HouseholdProjection.profiles",),
        dedup_key=None,
        proxy_inputs=("marital_status", "researchability"),
        rationale=(
            "How many adults a household has profiled is a fact about the club's first-party "
            "records and the operator's decisions, not about the household. Scoring it would "
            "make marital status an input by the shortest possible route and would punish a "
            "single-adult household for being one."
        ),
    ),
    _feature(
        key="monotone-household-projection",
        register_id="C41",
        disposition=Disposition.keep_canonical,
        target_dimension="all",
        title="The monotone max/OR household projection",
        source_issue="#283",
        classification=FeatureClass.canonical_scoring_factor,
        unit=ScoringUnit.household,
        lineage=("mip_contracts.profile_projection.project_household",),
        input_projection="mip_contracts.profile_projection.project_household",
        rationale=(
            "Listed for completeness and explicitly **not** #259's to admit: ADR-0023 §4 states "
            "it as a frozen invariant and #283 implemented it. It is the mechanism by which "
            "everything else stays monotone — adding a profiled adult can only extend maxima "
            "and ORs — so #259's obligation toward it is to admit nothing that breaks it."
        ),
    ),
)


def registry() -> tuple[CandidateFeature, ...]:
    """The candidate feature registry, in declaration order."""
    return CANDIDATE_FEATURE_REGISTRY


def feature(key: str) -> CandidateFeature:
    """One registry row by key."""
    for candidate in CANDIDATE_FEATURE_REGISTRY:
        if candidate.key == key:
            return candidate
    raise KeyError(key)


def feature_by_register_id(register_id: str) -> CandidateFeature:
    """One registry row by its ``C01``–``C41`` register position."""
    for candidate in CANDIDATE_FEATURE_REGISTRY:
        if candidate.register_id == register_id:
            return candidate
    raise KeyError(register_id)


def admitted_features() -> tuple[CandidateFeature, ...]:
    """Every feature admitted to the score.

    Non-empty since #618, and every row in it names the recorded decision that admitted it
    (``LOG.md:<date>:#618:<key>``), the builder that produces it, the dimension it feeds and
    the criterion that rolls it back. Admission stays a recorded decision per row; #618
    records fourteen of them and refuses the other twenty-seven, each for its own reason.
    """
    return tuple(
        candidate
        for candidate in CANDIDATE_FEATURE_REGISTRY
        if candidate.admission is AdmissionState.admitted
    )


def trial_features() -> tuple[CandidateFeature, ...]:
    """Every row registered for a measured, reversible #622 trial.

    These are *not* admitted: #618 registers a trial-eligible row with its builder, its
    rollback criterion and its blocker; #622 measures it and writes the admission event.
    """
    return tuple(
        candidate
        for candidate in CANDIDATE_FEATURE_REGISTRY
        if candidate.disposition is Disposition.trial_under_622
        or candidate.admission is AdmissionState.trial
    )


def features_for_dimension(name: str) -> tuple[CandidateFeature, ...]:
    """Every producing row whose primary, secondary or cross-cutting lane is ``name``."""
    if name not in DIMENSION_SCOPES:
        raise KeyError(name)
    return tuple(
        candidate
        for candidate in CANDIDATE_FEATURE_REGISTRY
        if candidate.target_dimension == name
        or name in candidate.secondary_dimensions
        or (candidate.target_dimension == "all" and name != "all")
    )


def admitted_measurement_keys() -> tuple[str, ...]:
    """The measurement keys #596 may read into the score, sorted.

    The filter is positive: a measurement whose key is absent from this tuple has no
    recorded admission decision and does not score, whatever produced it.
    """
    return tuple(
        sorted(
            candidate.measurement_key
            for candidate in admitted_features()
            if candidate.measurement_key
        )
    )


def features_in_class(classification: FeatureClass) -> tuple[CandidateFeature, ...]:
    """Every registry row in one class, in declaration order."""
    return tuple(
        candidate
        for candidate in CANDIDATE_FEATURE_REGISTRY
        if candidate.classification is classification
    )


class DispositionRow(NamedTuple):
    """One row of the published disposition matrix, in register order."""

    register_id: str
    key: str
    classification: str
    disposition: str
    target_dimension: str
    dedup_group: str
    closure_kind: str


def disposition_matrix() -> tuple[DispositionRow, ...]:
    """The 41-row disposition matrix, in register order.

    Each row is ``(register_id, key, classification, disposition, target_dimension,
    dedup_group, closure_kind)``, with ``""`` for an absent value. It is the machine-readable
    half of ``specs/epic-614/618-disposition-matrix.md``, and a test parses the document and
    compares the two so neither can drift.
    """
    return tuple(
        DispositionRow(
            candidate.register_id,
            candidate.key,
            candidate.classification.value,
            candidate.disposition.value,
            candidate.target_dimension or "",
            candidate.dedup_group or "",
            candidate.closure_kind.value if candidate.closure_kind else "",
        )
        for candidate in sorted(CANDIDATE_FEATURE_REGISTRY, key=lambda c: c.register_id)
    )


def prohibited_proxy_violations(candidate: CandidateFeature) -> tuple[str, ...]:
    """The hard-bar proxies this candidate would carry into an admitted feature.

    Non-empty for a closed row is expected and is the record of *why* it is closed. Non-empty
    for an admitted, trial or rolled-back row is unconstructible.
    """
    return tuple(sorted(set(candidate.proxy_inputs) & HARD_BAR_PROXY_KEYS))


def testable_proxy_inputs(candidate: CandidateFeature) -> tuple[str, ...]:
    """The testable proxies this candidate carries."""
    return tuple(sorted(set(candidate.proxy_inputs) & TESTABLE_PROXY_KEYS))


def unreviewed_testable_proxies(candidate: CandidateFeature) -> tuple[str, ...]:
    """The testable proxies this candidate carries with no evaluation recorded for them.

    Non-empty on an ``admitted`` row is unconstructible: a testable proxy is a hypothesis,
    and admitting one without the evaluation that measured it is the blanket admission this
    registry exists to refuse.
    """
    if candidate.evaluation_ref:
        return ()
    return testable_proxy_inputs(candidate)


def input_projections() -> tuple[str, ...]:
    """Every distinct dotted projection identifier the registry names, sorted.

    The property tests resolve these by name and exercise them, which is how a registry
    that imports no domain module still gets tested against the real projections.
    """
    return tuple(
        sorted({c.input_projection for c in CANDIDATE_FEATURE_REGISTRY if c.input_projection})
    )


#: The ledger's state domain is the registry's: one enum, so a persisted transition and a
#: registry row can never disagree about what ``trial`` or ``rolled_back`` means. (#618 S3
#: shipped a separate four-member ``FeatureAdmissionTransitionState`` ahead of S1; S1's
#: :class:`AdmissionState` carries the same members, so the name is kept as an alias.)
FeatureAdmissionTransitionState = AdmissionState


class FeatureAdmissionDecisionSource(StrEnum):
    """Who or what caused one admission transition (#622 owns the automatic judgment)."""

    registry_declaration = "registry_declaration"
    automatic_evaluation = "automatic_evaluation"
    automatic_rollback = "automatic_rollback"


class FeatureAdmissionEvent(BaseModel):
    """One append-only entry in the feature admission ledger (issue #618 S3 persistence).

    #622 owns the trial/adopt/rollback judgment; #618 provides the ablation hook and this
    writer. Every entry is a compare-and-set append against the ledger's current sequence
    (:func:`mip_store` ``record_feature_admission(event, expected_sequence=...)``), so two
    concurrent writers racing the same expected sequence can only ever have one win.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(min_length=1)
    sequence: int = Field(ge=1)
    feature_key: str = Field(min_length=1)
    from_state: FeatureAdmissionTransitionState | None
    to_state: FeatureAdmissionTransitionState
    feature_version: int = Field(ge=1)
    rollback_to_version: int | None = Field(default=None, ge=1)
    decision_source: FeatureAdmissionDecisionSource
    decision_ref: str = Field(min_length=1)
    evaluation_ref: str | None = None
    recorded_at: datetime
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_transition(self) -> FeatureAdmissionEvent:
        if self.from_state is self.to_state:
            raise ValueError("an admission event must change state")
        if (self.to_state is FeatureAdmissionTransitionState.rolled_back) != (
            self.rollback_to_version is not None
        ):
            raise ValueError(
                "rollback_to_version is required for, and only for, a rollback transition"
            )
        if (
            self.decision_source is FeatureAdmissionDecisionSource.automatic_rollback
            and self.to_state is not FeatureAdmissionTransitionState.rolled_back
        ):
            raise ValueError("an automatic_rollback decision must transition to rolled_back")
        return self


__all__ = [
    "ADMISSIBLE_QUALIFIERS",
    "ADMITTING_DISPOSITIONS",
    "DIMENSION_SCOPES",
    "CANDIDATE_FEATURE_REGISTRY",
    "DECAY_POLICY",
    "DEDUPLICATION_KEY",
    "HARD_BAR_PROXY_KEYS",
    "INADMISSIBLE_QUALIFIERS",
    "PRODUCING_DISPOSITIONS",
    "PROXY_REVIEWS",
    "PROXY_REVIEW_KEYS",
    "SIX_DIMENSIONS",
    "SCORING_LIFECYCLE_STATES",
    "TESTABLE_PROXY_KEYS",
    "TRIAL_BLOCKER",
    "AdmissionState",
    "CandidateFeature",
    "ClosureKind",
    "DispositionRow",
    "Disposition",
    "FeatureAdmissionDecisionSource",
    "FeatureAdmissionEvent",
    "FeatureAdmissionTransitionState",
    "FeatureClass",
    "FeatureStatus",
    "ProxyReview",
    "ScoringUnit",
    "admitted_features",
    "admitted_measurement_keys",
    "disposition_matrix",
    "feature",
    "feature_by_register_id",
    "features_for_dimension",
    "features_in_class",
    "prohibited_proxy_violations",
    "input_projections",
    "testable_proxy_inputs",
    "unreviewed_testable_proxies",
    "trial_features",
]
