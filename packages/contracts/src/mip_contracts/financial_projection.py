"""The read side of a financial evidence record (issue #253 §3–§5).

:mod:`mip_contracts.financial` is the vocabulary and the payload. This module is everything
that reads a *record*: the qualifier pairing, the event grouping, the amounts a dossier may
state, and — the point of the whole slice — the deterministic rules saying which records
may ever be **considered** for a capacity, liquidity or philanthropic-capacity judgment.

It lives in ``contracts`` for the reason :mod:`mip_contracts.role_projection` and
:mod:`mip_contracts.conflict_projection` do: the component dependency rail (Architecture
E.1) lets a package depend on ``contracts`` and on no other component, so a projection that
``assembler``, ``workbench`` and ``research`` must all agree on cannot live in any one of
them.

Four properties are the point of the module:

* **Nothing is admitted.** :func:`may_be_considered_for_personal_capacity` returns a
  *permission for issue #259 to consider*, and #259 is the only gate that can ever open
  scoring (ADR-0022 §7; ADR-0021 §1). ``scoring_eligibility`` keeps its baseline CHECK, and
  no module here is importable by :mod:`mip_scoring`.
* **Firm, fund and foundation scale has no path at all.** The permission functions do not
  merely decline those records — there is no other function in this package that returns
  anything a capacity consumer could use, so "prohibited entirely" is the absence of a code
  path rather than a branch that happens not to be taken (spec §6.3).
* **Nothing sums.** There is deliberately no ``total_amount``. :func:`stated_amounts`
  returns each figure separately, carrying its own :class:`~mip_contracts.financial.AmountKind`
  and entity, because a fund's $48M, a second fund's $61M and a firm's $140M AUM are
  three figures about three different things and adding any two is value inflation
  (spec §4).
* **Nothing is averaged.** Two records disagreeing about a value stay two records under one
  ``proposition_key``. :mod:`mip_contracts.conflict_projection` owns the conflict set, and
  this module never picks a winner on the way to a screen (ADR-0021 §6, §9).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from .financial import AmountKind, AmountPrecision, FinancialRecordDetail
from .ids import EvidenceRecordId, PersonId

#: ADR-0022 §7's "Prohibited entirely" rows, restated for this domain (spec §5). These four
#: are barred outright rather than gated on #259: entity scale is not personal capacity,
#: and an unattributed record has established nothing about anyone.
PROHIBITED_ENTIRELY: frozenset[EvidenceSubjectAttribution] = frozenset(
    {
        EvidenceSubjectAttribution.firm,
        EvidenceSubjectAttribution.fund,
        EvidenceSubjectAttribution.foundation,
        EvidenceSubjectAttribution.other,
    }
)

#: Everything ADR-0022 §7 bars from *capacity* in any form. Adds the three relationship
#: classes: a parent's parcel, an adult child's business and a spouse's fund are real
#: sourced evidence about real people, and none of them is the subject's money (spec §0
#: Ground Rule 5). ``spouse`` may reach affinity and household fit after #259 and never
#: capacity, liquidity or property, which is why it is here rather than above.
#:
#: The "after #259" half of that §7 row is a gate, and it is held next to the household
#: feature it gates: :data:`mip_contracts.regional_projection.SPOUSE_HOUSEHOLD_FIT_ADMITTED_BY_259`,
#: ``False`` because #259 ruled spouse affinity **not admitted** (ADR-0025 §3.3). This
#: module never widens on it — nothing here admits ``spouse`` to anything, whichever way
#: that constant is set — and the two modules are held to citing one rule by
#: ``packages/contracts/tests/test_issue_306_spouse_household_feature_gate.py``.
PROHIBITED_FROM_CAPACITY: frozenset[EvidenceSubjectAttribution] = PROHIBITED_ENTIRELY | frozenset(
    {
        EvidenceSubjectAttribution.spouse,
        EvidenceSubjectAttribution.parent,
        EvidenceSubjectAttribution.adult_child,
    }
)


def financial_records(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """The records carrying a financial detail, in the order supplied."""
    return tuple(record for record in records if isinstance(record.detail, FinancialRecordDetail))


def qualifiers_by_target(
    records: Iterable[EvidenceRecord],
) -> dict[EvidenceRecordId, tuple[EvidenceRecord, ...]]:
    """Every qualifier, indexed by the record it constrains (ADR-0021 §6; spec §2.4).

    A qualifier has no independent proposition — "financial terms were not disclosed" says
    nothing on its own — so the only useful shape for it is beside its referent. The
    contract and the table both refuse a qualifier that names nothing, so every record
    returned here has a target by construction.
    """
    grouped: dict[EvidenceRecordId, list[EvidenceRecord]] = {}
    for record in records:
        if record.record_kind is EvidenceRecordKind.qualifier and record.qualifies_record_id:
            grouped.setdefault(record.qualifies_record_id, []).append(record)
    return {target: tuple(group) for target, group in grouped.items()}


def qualifiers_for(
    record: EvidenceRecord, others: Iterable[EvidenceRecord]
) -> tuple[EvidenceRecord, ...]:
    """The qualifiers constraining one record."""
    return qualifiers_by_target(others).get(record.record_id, ())


def is_qualified(record: EvidenceRecord, others: Iterable[EvidenceRecord]) -> bool:
    """Whether some record in ``others`` constrains this one.

    A qualified amount is never rendered without its qualifier (spec §2.4), and this is the
    question a renderer asks to honour that.
    """
    return bool(qualifiers_for(record, others))


def suppresses_the_personal_bridge(qualifier: EvidenceRecord) -> bool:
    """Whether a qualifier withdraws its target's personal bridge (spec §2.4).

    Every qualifier does. "A disclaimer of beneficial ownership is the strongest possible
    statement that the amount is not personally held", and an undisclosed-terms note is a
    statement that the figure beside it is not the source's own. The escape hatch the spec
    allows — the source separately establishing the bridge — is a *different record* with
    its own basis, so it needs no exception here: it would be its own assertion, not this
    qualifier's target.
    """
    return qualifier.record_kind is EvidenceRecordKind.qualifier


def _is_readable_assertion(record: EvidenceRecord) -> bool:
    """Shared preconditions: an assertion, uncontested, and not awaiting a human.

    A contradicted record cannot resolve a positive canonical slot; in this architecture it
    cannot resolve any slot at all, so it cannot be *considered* for one either (ADR-0021
    §6; spec §3). A ``requires_human_resolution`` record is by definition not yet anybody's
    to read.
    """
    if record.record_kind is not EvidenceRecordKind.assertion:
        return False
    if record.temporal_status is EvidenceTemporalStatus.contradicted:
        return False
    return record.scoring_eligibility is EvidenceScoringEligibility.non_scoring


def may_be_considered_for_personal_capacity(
    record: EvidenceRecord, *, others: Sequence[EvidenceRecord] = ()
) -> bool:
    """Whether issue #259 may ever *look at* this record for a personal capacity judgment.

    **This is a permission, not an admission.** Nothing in this package calls it to score
    anything; ``scoring_eligibility`` still cannot say ``scoring_candidate``, and
    :mod:`mip_scoring` imports no module in this layer. It exists so the boundary is one
    testable function rather than a rule restated in every future consumer.

    Every clause is ADR-0022 §7 or spec §5, and each one is a way the boundary could
    otherwise be crossed:

    * the record carries a **financial** detail. A role record is #252's and answers a
      different question;
    * ``subject_attribution`` is ``primary_person``. Firm, fund, foundation and ``other``
      are prohibited entirely; spouse, parent and adult child are prohibited from capacity
      in every form — a relative's asset is never the subject's;
    * ``personal_bridge_supported`` is ``True``. Attribution says whose *evidence* this is;
      the bridge says whether the source stated the person's interest in the *amount*. Both
      are required, and requiring only the first is how ``run-ee50a597a09c-c16`` — the
      subject named personally, over a firm's shares — would have become her money;
    * no qualifier constrains it. A beneficial-ownership disclaimer is the strongest
      available statement that the amount is not personally held (spec §2.4);
    * it is a live, uncontested assertion (:func:`_is_readable_assertion`).

    Note what is *not* here: no combination rule, no accumulation, no threshold. Whether
    several independent personal indicators may combine is #259's correlation analysis and
    this spec combines nothing (spec §8.2).
    """
    detail = record.detail
    if not isinstance(detail, FinancialRecordDetail):
        return False
    if not _is_readable_assertion(record):
        return False
    if record.subject_attribution is not EvidenceSubjectAttribution.primary_person:
        return False
    if not detail.personal_bridge_supported:
        return False
    return not any(suppresses_the_personal_bridge(q) for q in qualifiers_for(record, others))


def may_be_considered_for_a_household_feature(
    record: EvidenceRecord, *, others: Sequence[EvidenceRecord] = ()
) -> bool:
    """Whether #259 may look at this record for a **household-level** feature (spec §5).

    ``household`` attribution is eligible "only for jointly-evidenced facts under ADR-0022
    §3, and only for household-level features. Never for an individual capacity floor." The
    machine-checkable form of "jointly evidenced" is
    :attr:`~mip_contracts.financial.FinancialRecordDetail.joint_instrument`: both partners
    named as co-holders on **one instrument**, which is the test ADR-0022 §3 states — the
    instrument, not the benefit.

    A joint *act* — a co-chaired gala, a co-listed donor line — leaves that flag ``False``
    and is refused here, which is ADR-0022 §8's closing paragraph made executable.

    ``spouse`` is refused here too, and by the narrower of the two available reasons: §7
    permits it to reach household fit only *after* #259, and this function never consults
    that gate because a *financial* household feature is a joint-instrument question in the
    first place. :func:`mip_contracts.regional_projection.household_feature_records` is
    where the same §7 row's deferred half is expressed as a gate, on
    :data:`~mip_contracts.regional_projection.SPOUSE_HOUSEHOLD_FIT_ADMITTED_BY_259`. If that
    gate ever opens, this function is the one to re-read — opening it there does not open it
    here, and it should not.
    """
    detail = record.detail
    if not isinstance(detail, FinancialRecordDetail):
        return False
    if not _is_readable_assertion(record):
        return False
    if record.subject_attribution is not EvidenceSubjectAttribution.household:
        return False
    if not detail.joint_instrument:
        return False
    return not any(suppresses_the_personal_bridge(q) for q in qualifiers_for(record, others))


def named_holder_groundings(
    record: EvidenceRecord, named_holders: Sequence[PersonId]
) -> tuple[PersonId, ...]:
    """The profiles a **joint instrument** may ground the same-named slot on (spec §2.3).

    ADR-0022 §3 and ADR-0023 §5: a joint instrument "attributes to ``household`` and to
    each named person", and under #283 may ground the same-named slot on each profile whose
    holder is named on the instrument. The subject is himself a named owner, so the slot is
    grounded on his own presence and not on his partner's.

    Returns nothing for a joint *act*, for a record with no financial detail, and for an
    individually-held one — an individual interest attaches to one profile through
    ``person_id`` and has nothing to spread. Deduplication for the household is
    :func:`distinct_financial_events`' job: the instrument is one event however many
    profiles it grounds, so it counts once (ADR-0023 §4).
    """
    detail = record.detail
    if not isinstance(detail, FinancialRecordDetail) or not detail.joint_instrument:
        return ()
    if record.subject_attribution is not EvidenceSubjectAttribution.household:
        return ()
    return tuple(dict.fromkeys(named_holders))


def distinct_financial_events(records: Iterable[EvidenceRecord]) -> tuple[str, ...]:
    """The distinct underlying events these records describe, first-seen order (spec §4).

    One transaction is one ``underlying_event_key`` however many outlets cover it: ten
    articles about one acquisition strengthen provenance and never multiply value (ADR-0021
    §3). Under #283 this binds *across* profiles too — a jointly-reported event mentioned in
    both adults' research footprints counts once for the household (ADR-0023 §4).

    Keys, not a count. A number is one step from a feature, and #259 owns whether any
    derived feature over this layer is admitted at all.
    """
    seen: dict[str, None] = {}
    for record in records:
        seen.setdefault(record.underlying_event_key or str(record.record_id), None)
    return tuple(seen)


@dataclass(frozen=True)
class StatedAmount:
    """One figure exactly as a source stated it, with whose it is attached.

    Frozen, and carrying no ``value`` accessor that flattens a band into a point. A caller
    that wants "how much" has to say which of ``minor_units``, ``band_low`` and
    ``band_high`` it means, which is the smallest possible obstacle to averaging two of
    them and the reason the obstacle exists (spec §3).
    """

    record_id: EvidenceRecordId
    entity_name: str
    amount_kind: AmountKind
    precision: AmountPrecision
    currency: str
    minor_units: int | None
    band_low: int | None
    band_high: int | None

    @property
    def is_entity_scale(self) -> bool:
        return self.amount_kind in {AmountKind.firm, AmountKind.fund, AmountKind.foundation}


def stated_amounts(records: Iterable[EvidenceRecord]) -> tuple[StatedAmount, ...]:
    """Every stated figure, separately, in the order supplied.

    There is deliberately **no** ``total_amount``, ``sum_amounts`` or ``net_worth``
    function in this module or in this package. Fund II's $48M and Fund III's $61M do not
    sum into anything, and neither sums into the firm's $140M AUM, which is a third figure
    about a fourth thing (spec §4). A consumer that wants a total has to write the addition
    itself, in its own code, where a reviewer can see it.
    """
    out: list[StatedAmount] = []
    for record in financial_records(records):
        detail = record.detail
        assert isinstance(detail, FinancialRecordDetail)  # noqa: S101 - narrowed above
        if not detail.states_an_amount or detail.amount_kind is None or detail.currency is None:
            continue
        out.append(
            StatedAmount(
                record_id=record.record_id,
                entity_name=detail.entity_name,
                amount_kind=detail.amount_kind,
                precision=detail.amount_precision,
                currency=detail.currency,
                minor_units=detail.amount_minor_units,
                band_low=detail.band_low,
                band_high=detail.band_high,
            )
        )
    return tuple(out)


def amount_phrase(detail: FinancialRecordDetail) -> str:
    """How a dossier states one figure, including when there is none (spec §7).

    Four shapes, and the honest one is the default. A band renders as a band and never as
    "about $6,000"; an open band keeps its open side open; an undisclosed amount says so
    rather than rendering as blank, because a blank reads as an oversight and "the source
    did not say" is information. A quantity renders as a quantity with its unit, and is
    never converted into money.
    """
    parts: list[str] = []
    currency = detail.currency or ""
    if detail.amount_minor_units is not None:
        figure = f"{currency} {detail.amount_minor_units / 100:,.2f}".strip()
        if detail.amount_precision is AmountPrecision.reported_estimate:
            parts.append(f"reported at {figure}")
        else:
            parts.append(f"stated at {figure}")
    elif detail.band_low is not None and detail.band_high is not None:
        parts.append(
            f"stated within {currency} {detail.band_low / 100:,.2f}"
            f"–{currency} {detail.band_high / 100:,.2f}"
        )
    elif detail.band_low is not None:
        parts.append(f"stated at more than {currency} {detail.band_low / 100:,.2f}")
    elif detail.band_high is not None:
        parts.append(f"stated at less than {currency} {detail.band_high / 100:,.2f}")
    else:
        parts.append("no amount stated by the source")
    if detail.quantity is not None:
        parts.append(f"quantity {detail.quantity:f} {detail.quantity_unit}, not a valuation")
    return "; ".join(parts)


__all__ = [
    "PROHIBITED_ENTIRELY",
    "PROHIBITED_FROM_CAPACITY",
    "StatedAmount",
    "amount_phrase",
    "distinct_financial_events",
    "financial_records",
    "is_qualified",
    "may_be_considered_for_a_household_feature",
    "may_be_considered_for_personal_capacity",
    "named_holder_groundings",
    "qualifiers_by_target",
    "qualifiers_for",
    "stated_amounts",
    "suppresses_the_personal_bridge",
]
