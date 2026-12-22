"""Transactions, ownership, valuations and philanthropic giving (issue #253).

Twenty-six sourced claims in the Issue #239 corpus carry a financial figure, and the
figures are about six different things: a person, a household, a firm, a fund, a
foundation, a parcel, a transaction. The system had one place to put any of them — three
compact capacity slots — so the only two outcomes available were "this is the subject's
money" and "this is discarded". Both are wrong for a $1B fund a spouse led, and it is the
first of those two that ADR-0022 §7 exists to make unreachable.

This module is #253's shape, and like :mod:`mip_contracts.roles` it is deliberately **a
discriminator plus a detail payload inside the existing**
:class:`~mip_contracts.evidence.EvidenceRecord` — no new table and no new contract
(ADR-0021 follow-up 3; spec §0 Ground Rule 3). The record already owns provenance,
attribution, temporal status, conflict membership and deduplication.

Five properties are structural here rather than conventional, because each is a rail the
corpus proved the system needs:

* **Whose amount it is, is not whose evidence it is.** :class:`AmountKind` and
  ``subject_attribution`` are separate fields on purpose. ``run-ee50a597a09c-c16`` — Castellan's voting and dispositive power over Ledgershare shares held by Tamarack Capital's
  GP entities — is ``primary_person`` *evidence* about a ``firm`` *amount*. Collapsing the
  two is exactly how a firm figure becomes a person's (spec §2.2).
* **`personal_bridge_supported` is the whole rail in one field.** It defaults ``False``,
  and it may be set ``True`` only when the source itself states the person's ownership or
  economic interest in the amount. It is never derived from a role, a title, a founder
  relationship, or a share of a firm's AUM, and the payload refuses it outright for a
  ``firm``, ``fund``, ``foundation`` or ``transaction`` amount — those four have no person
  to bridge to (spec §2.1; ADR-0022 §7).
* **Nothing here is a personal amount by inheritance.** ``foundation_assets`` is a
  foundation's, ``assets_under_management`` is a firm's or a fund's, and
  ``attributed_exit_proceeds`` is available only where the source attributes proceeds to a
  person — which is what makes "a fund close is a financing, never an exit" a construction
  error rather than a convention (spec §5.1).
* **An amount is never inferred.** A share count is a :attr:`FinancialRecordDetail.quantity`
  and structurally not money; a band is a band and never its midpoint; an open band
  ("over $1 billion") keeps its missing side missing; an ``as_of_date`` never becomes an
  interval. There is no arithmetic in this module at all (spec §0 Ground Rule 8).
* **A qualified amount carries its qualifier.** The qualifier itself is an ADR-0021 §6
  ``record_kind='qualifier'`` record naming its target, refused by contract and by table
  when it names nothing; what lives here is the consequence — a qualifier record may never
  assert a personal bridge (spec §2.4), enforced on :class:`EvidenceRecord`.

Everything that *reads* a record — the capacity-consideration permissions, the qualifier
pairing, the event grouping and the refusal to sum — lives in
:mod:`mip_contracts.financial_projection`, exactly as #252 split
:mod:`mip_contracts.role_projection` off from the payload.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .roles import normalize_organization_key


class FinancialRecordSubtype(StrEnum):
    """The frozen #253 vocabulary (spec §2.1).

    Twelve members, separated by *semantics a consumer must not conflate*. The separations
    that matter are not stylistic:

    * ``personal_ownership_interest`` versus ``entity_transaction``: an interest a source
      states a person holds, against a transaction or holding belonging to a company or a
      fund. A firm's 6.2% position in a portfolio company is the second, never the first.
    * ``attributed_exit_proceeds`` versus ``entity_transaction``: proceeds a source
      attributes to a person, against a financing. A fund close is a financing, and
      ADR-0022 §8 is unambiguous that it is not a liquidity event for anybody (spec §5.1).
    * ``donation_amount`` versus ``donor_band`` versus ``nonprofit_participation``: a
      stated figure, a stated range, and a listing or an honour that states no amount at
      all. Co-chairing a gala is the third and must never acquire a figure (spec §5.1).
    * ``foundation_assets`` versus ``foundation_role``: a corpus, and a trusteeship. The
      first is prohibited entirely from capacity for anyone; the second carries no amount.
    """

    personal_ownership_interest = "personal_ownership_interest"
    attributed_exit_proceeds = "attributed_exit_proceeds"
    entity_transaction = "entity_transaction"
    assets_under_management = "assets_under_management"
    capital_commitment = "capital_commitment"
    property_assessed_value = "property_assessed_value"
    compensation_or_stock_award = "compensation_or_stock_award"
    donation_amount = "donation_amount"
    donor_band = "donor_band"
    foundation_role = "foundation_role"
    foundation_assets = "foundation_assets"
    nonprofit_participation = "nonprofit_participation"


class AmountKind(StrEnum):
    """**Whose amount it is** — distinct from whose *evidence* the record is (spec §2.2).

    A record's ``subject_attribution`` answers "whose observation is this?"; this answers
    "what does the number describe?". The two are independent, and the corpus needs them
    to be: an SEC filing naming the subject personally can report a figure that belongs
    entirely to a fund she manages.
    """

    personal = "personal"
    household = "household"
    firm = "firm"
    fund = "fund"
    foundation = "foundation"
    property = "property"
    transaction = "transaction"


class AmountPrecision(StrEnum):
    """How precisely the source stated the figure (spec §2.1).

    ``undisclosed`` is the honest member and the common one. It covers a source that says
    terms were not disclosed, a share count with no valuation, a percentage stake with no
    price, and a donor listing that names no figure. It never means zero, and it is never
    a weaker version of ``exact``.
    """

    exact = "exact"
    reported_estimate = "reported_estimate"
    band = "band"
    undisclosed = "undisclosed"


#: The three attributions ADR-0022 §7 bars outright rather than gating on #259, expressed
#: here as amount kinds. Firm, fund and foundation scale is never personal capacity — "not
#: with a caveat, not with a discount, not as a weak signal" (spec §0 Ground Rule 4).
ENTITY_SCALE_AMOUNT_KINDS: frozenset[AmountKind] = frozenset(
    {AmountKind.firm, AmountKind.fund, AmountKind.foundation}
)

#: The amount kinds a stated personal bridge can even be *about*. A transaction's value is
#: the transaction's — deal volume handled by an employer is not personal (ADR-0022 §8,
#: spec §5.1 restatement 3) — so the four excluded kinds are the entity trio plus
#: ``transaction``. A ``property`` amount stays available because a deed states ownership,
#: and what an assessment may *mean* is #254's question rather than this module's.
BRIDGEABLE_AMOUNT_KINDS: frozenset[AmountKind] = frozenset(
    {AmountKind.personal, AmountKind.household, AmountKind.property}
)

#: Subtypes that never carry a figure. A listing, an honour, a trusteeship and a
#: co-chairship are participation, and giving one an amount is the failure ADR-0022 §8
#: names for ``run-d5e43c4b38b9-c15`` (spec §5.1 restatement 4).
AMOUNTLESS_SUBTYPES: frozenset[FinancialRecordSubtype] = frozenset(
    {
        FinancialRecordSubtype.nonprofit_participation,
        FinancialRecordSubtype.foundation_role,
    }
)

#: Subtypes whose amount kind is fixed by what the subtype *means*. Enforced rather than
#: documented, because each entry is a place a figure could otherwise change owners: an
#: AUM figure that claimed to be ``personal`` would be the epic's binding principle
#: violated by a field assignment.
SUBTYPE_AMOUNT_KINDS: dict[FinancialRecordSubtype, frozenset[AmountKind]] = {
    FinancialRecordSubtype.attributed_exit_proceeds: frozenset({AmountKind.personal}),
    FinancialRecordSubtype.assets_under_management: frozenset({AmountKind.firm, AmountKind.fund}),
    FinancialRecordSubtype.foundation_assets: frozenset({AmountKind.foundation}),
    FinancialRecordSubtype.property_assessed_value: frozenset({AmountKind.property}),
    FinancialRecordSubtype.compensation_or_stock_award: frozenset(
        {AmountKind.personal, AmountKind.household}
    ),
    FinancialRecordSubtype.personal_ownership_interest: frozenset(
        {AmountKind.personal, AmountKind.household, AmountKind.property}
    ),
    FinancialRecordSubtype.entity_transaction: frozenset(
        {AmountKind.firm, AmountKind.fund, AmountKind.foundation, AmountKind.transaction}
    ),
    FinancialRecordSubtype.capital_commitment: frozenset(
        {AmountKind.firm, AmountKind.fund, AmountKind.personal, AmountKind.household}
    ),
}

#: The fallback for a subtype :data:`SUBTYPE_AMOUNT_KINDS` does not constrain.
ANY_AMOUNT_KIND: frozenset[AmountKind] = frozenset(AmountKind)

_CURRENCY = re.compile(r"^[A-Z]{3}$")


class FinancialRecordDetail(BaseModel):
    """The typed payload a financial evidence record carries (spec §2.1).

    Frozen and ``extra="forbid"`` like every contract here, and narrow on purpose: it adds
    domain shape and re-implements nothing the record already owns. There is no source, no
    confidence, no attribution and no proposition key in this payload.

    There is also no total, no rank, no band midpoint and no wealth estimate. The absence
    is the design: a consumer that wanted to turn a firm's AUM into a household's capacity
    would have to write the arithmetic itself, in the open, rather than read a field.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    subtype: FinancialRecordSubtype
    #: The company, fund, foundation, charity or counterparty the figure is *about*, as the
    #: source names it. Kept beside the derived key so the normalization stays auditable.
    entity_name: str = Field(min_length=1)
    #: :func:`~mip_contracts.roles.normalize_organization_key` of ``entity_name``, and
    #: validated to be exactly that. Shared with #252 deliberately: "Tamarack Capital" in a
    #: role record and in a fund record must be one key, and two normalizations would be
    #: two answers to that question.
    entity_key: str = Field(min_length=1)

    #: Whose amount it is. ``None`` where the record states no amount at all — a qualifier,
    #: a donor listing, a trusteeship (spec §6.1's "—" rows).
    amount_kind: AmountKind | None = None
    amount_precision: AmountPrecision
    #: Minor units (cents for USD), so no float ever touches a stated figure.
    amount_minor_units: int | None = Field(default=None, ge=0)
    #: ISO-4217, uppercase. Required with any figure, because "$12 million" and
    #: "€12 million" are different claims and a currencyless amount cannot say which.
    currency: str | None = None
    #: A banded figure's bounds, in minor units. Either side may be absent: "closed at over
    #: $1 billion" is a floor with no stated ceiling, and inventing one would be the
    #: amount-inference this spec's Ground Rule 8 forbids.
    band_low: int | None = Field(default=None, ge=0)
    band_high: int | None = Field(default=None, ge=0)

    #: A stated non-monetary quantity — 41,000 shares, 25 percent, 41 garages — with
    #: the unit the source used. **This is structurally not money.** A share count is a
    #: share count in 2007 and in 2026, and there is no function anywhere in this package
    #: that turns one into a value (spec §0 Ground Rule 8).
    quantity: Decimal | None = None
    quantity_unit: str | None = None

    #: What the source dates the figure to. A single date is a point, never an interval.
    as_of_date: date | None = None
    #: The period the figure covers, where the source states one — a fiscal year on a Form
    #: 990, an award year on a proxy. Absent is the common case and stays absent.
    period_start: date | None = None
    period_end: date | None = None

    #: Whether the source *states* the person's ownership or economic interest in this
    #: amount. ``False`` by default and never derived from a role, a title, a founder
    #: relationship or a percentage of a firm's AUM (spec §2.1).
    personal_bridge_supported: bool = False
    #: The source sentence that establishes the bridge. Mandatory with the bridge and
    #: forbidden without it: a bridge with no stated basis is the inference the flag exists
    #: to prevent, wearing the flag's clothes.
    personal_bridge_basis: str | None = None

    #: Whether both partners are named as co-holders on **one instrument** — a deed, a
    #: single gift, a single honour naming both (ADR-0022 §3). The test is the instrument,
    #: not the benefit: a co-chaired gala and a co-listed donor line are joint *acts* and
    #: leave this ``False``. It is the one thing that distinguishes the two, and ADR-0022
    #: §3 makes the distinction load-bearing, so it is stored rather than re-read from
    #: claim text later (spec §2.3).
    joint_instrument: bool = False

    @model_validator(mode="after")
    def _key_matches_the_name(self) -> FinancialRecordDetail:
        expected = normalize_organization_key(self.entity_name)
        if self.entity_key != expected:
            raise ValueError(
                f"entity_key {self.entity_key!r} is not the normalization of "
                f"{self.entity_name!r} ({expected!r}); a hand-set key is how one entity "
                "splits into two, or two collapse into one (#253 §2.1)"
            )
        return self

    @model_validator(mode="after")
    def _an_amount_is_a_figure_or_a_band_and_never_both(self) -> FinancialRecordDetail:
        """One figure, one shape, matching the precision the source earned.

        A record carrying both a point figure and a band claims two incompatible readings
        of one sentence, and a consumer picking between them would be choosing a number
        the source never gave.
        """
        has_figure = self.amount_minor_units is not None
        has_band = self.band_low is not None or self.band_high is not None
        if has_figure and has_band:
            raise ValueError(
                "a financial detail carries a stated figure or a band, never both; two "
                "shapes of one amount is how a band acquires a midpoint (#253 §2.1)"
            )
        if self.amount_precision is AmountPrecision.band:
            if not has_band:
                raise ValueError(
                    "amount_precision='band' with no band_low and no band_high states a "
                    "range the record does not have"
                )
        elif has_band:
            raise ValueError(
                f"a band needs amount_precision='band', not {self.amount_precision.value!r}"
            )
        if self.amount_precision in (AmountPrecision.exact, AmountPrecision.reported_estimate):
            if not has_figure:
                raise ValueError(
                    f"amount_precision={self.amount_precision.value!r} claims a stated "
                    "figure; a record with no figure is 'undisclosed', which is honest"
                )
        elif self.amount_precision is AmountPrecision.undisclosed and has_figure:
            raise ValueError(
                "amount_precision='undisclosed' cannot carry an amount_minor_units figure"
            )
        if (
            self.band_low is not None
            and self.band_high is not None
            and self.band_high < self.band_low
        ):
            raise ValueError("a band's high bound precedes its low bound")
        return self

    @model_validator(mode="after")
    def _a_currency_travels_with_every_figure(self) -> FinancialRecordDetail:
        money = self.amount_minor_units is not None or self.band_low is not None
        money = money or self.band_high is not None
        if money and not self.currency:
            raise ValueError(
                "a stated money figure needs its currency: '12 million' does not say "
                "which currency, and a consumer may not assume one"
            )
        if self.currency is not None:
            if not money:
                raise ValueError("a currency with no figure states the denomination of nothing")
            if not _CURRENCY.match(self.currency):
                raise ValueError(
                    f"currency {self.currency!r} is not an uppercase ISO-4217 alphabetic code"
                )
        return self

    @model_validator(mode="after")
    def _an_amount_kind_travels_with_the_amount(self) -> FinancialRecordDetail:
        """A figure with no stated owner is a figure a reader will assign one to."""
        has_amount = (
            self.amount_minor_units is not None
            or self.band_low is not None
            or self.band_high is not None
        )
        if has_amount and self.amount_kind is None:
            raise ValueError(
                "a stated amount must say whose it is; an amount_kind of None with a "
                "figure is the collapse #253 §2.2 exists to prevent"
            )
        # A subtype with no entry constrains nothing: `donation_amount` and `donor_band`
        # are about a gift whoever made it, and over-constraining them would force a wrong
        # subtype onto an honest row.
        permitted = SUBTYPE_AMOUNT_KINDS.get(self.subtype, ANY_AMOUNT_KIND)
        if self.amount_kind is not None and self.amount_kind not in permitted:
            raise ValueError(
                f"subtype {self.subtype.value!r} cannot describe a "
                f"{self.amount_kind.value!r} amount; permitted: "
                f"{sorted(kind.value for kind in permitted)} (#253 §5.1)"
            )
        return self

    @model_validator(mode="after")
    def _a_quantity_is_not_an_amount(self) -> FinancialRecordDetail:
        """A share count, a percentage or a unit count, with the unit the source used.

        The pair travels together or not at all. A bare number with no unit is the thing a
        later reader multiplies by a share price, and "no personal value from a share
        count" is one of this spec's four ground-rule inference bars.
        """
        if (self.quantity is None) != (self.quantity_unit is None):
            raise ValueError(
                "a quantity and its unit travel together; a unitless count is the first "
                "half of an inferred valuation (#253 §0 rule 8)"
            )
        if self.quantity_unit is not None and not self.quantity_unit.strip():
            raise ValueError("a quantity_unit is a unit or is absent; a blank string is neither")
        return self

    @model_validator(mode="after")
    def _the_period_runs_forwards_and_is_never_invented(self) -> FinancialRecordDetail:
        if self.period_start and self.period_end and self.period_end < self.period_start:
            raise ValueError("a financial detail's period_end precedes its period_start")
        return self

    @model_validator(mode="after")
    def _the_personal_bridge_shows_its_source(self) -> FinancialRecordDetail:
        """The single most load-bearing validator in the module (spec §2.1, §0 rule 4).

        Three refusals, and each one is a way the bridge could otherwise be faked:

        * a bridge with no basis is an assertion with no source sentence behind it;
        * a basis with no bridge records a justification for a claim nobody made;
        * a bridge over a ``firm``, ``fund``, ``foundation`` or ``transaction`` amount is
          the entity-scale-becomes-personal-capacity failure itself. ADR-0022 §7 bars the
          first three outright rather than gating them on #259, and a transaction's value
          belongs to the transaction. There is no person in any of the four for an
          interest to be *in*.
        """
        basis = (self.personal_bridge_basis or "").strip()
        if self.personal_bridge_supported:
            if not basis:
                raise ValueError(
                    "personal_bridge_supported=True requires personal_bridge_basis naming "
                    "the source sentence that states the person's ownership or economic "
                    "interest; a bridge with no basis is an inference (#253 §2.1)"
                )
            if self.amount_kind is not None and self.amount_kind not in BRIDGEABLE_AMOUNT_KINDS:
                raise ValueError(
                    f"a {self.amount_kind.value!r} amount can carry no personal bridge: "
                    "firm, fund and foundation scale is never personal capacity "
                    "(ADR-0022 §7), and a transaction's value is the transaction's "
                    "(ADR-0022 §8)"
                )
        elif basis:
            raise ValueError(
                "personal_bridge_basis with personal_bridge_supported=False records a "
                "justification for a bridge the record does not assert"
            )
        return self

    @model_validator(mode="after")
    def _participation_carries_no_amount(self) -> FinancialRecordDetail:
        """A listing, an honour or a trusteeship states no figure (spec §5.1 restatement 4).

        Co-chairing a gala is participation. ADR-0022 §8 dispositions a benefit
        co-chairship as exactly that, and the way to guarantee it "must never acquire a
        figure" is to make the figure unconstructible rather than merely unwritten.
        """
        if self.subtype not in AMOUNTLESS_SUBTYPES:
            return self
        if (
            self.amount_minor_units is not None
            or self.band_low is not None
            or self.band_high is not None
            or self.amount_kind is not None
            or self.amount_precision is not AmountPrecision.undisclosed
        ):
            raise ValueError(
                f"subtype {self.subtype.value!r} states no amount: it is participation or "
                "governance, and giving it a figure is exactly what ADR-0022 §8 refuses "
                "for the benefit co-chairship (#253 §5.1)"
            )
        return self

    @model_validator(mode="after")
    def _a_band_subtype_carries_a_band(self) -> FinancialRecordDetail:
        if (
            self.subtype is FinancialRecordSubtype.donor_band
            and self.amount_precision is not AmountPrecision.band
        ):
            raise ValueError(
                "a donor_band record carries a band; a tier collapsed to a point figure "
                "is a gift the source never reported"
            )
        return self

    @model_validator(mode="after")
    def _attributed_proceeds_are_actually_attributed(self) -> FinancialRecordDetail:
        """ "Attributed" is a claim about the source, so the source has to have made it.

        This is what makes spec §5.1 restatement 1 structural: a fund close carries a
        ``fund`` amount kind, a ``fund`` amount kind can carry no bridge, and
        ``attributed_exit_proceeds`` requires one. ``run-ee50a597a09c-c18`` therefore
        cannot be typed as an exit no matter who writes the record.
        """
        if (
            self.subtype is FinancialRecordSubtype.attributed_exit_proceeds
            and not self.personal_bridge_supported
        ):
            raise ValueError(
                "attributed_exit_proceeds requires personal_bridge_supported=True: "
                "proceeds are 'attributed' only where the source attributes them to the "
                "person. A financing is entity_transaction (#253 §5.1)"
            )
        return self

    @property
    def entity_display_name(self) -> str:
        """The entity this record's figure is about, for a render that must name it.

        Shared name with :class:`~mip_contracts.roles.RoleRecordDetail` so a consumer
        holding an :data:`~mip_contracts.evidence.EvidenceRecordDetail` union can print the
        subject of either without narrowing the type first.
        """
        return self.entity_name

    @property
    def states_an_amount(self) -> bool:
        """Whether the source gave a figure or a range at all."""
        return (
            self.amount_minor_units is not None
            or self.band_low is not None
            or self.band_high is not None
        )

    @property
    def is_entity_scale(self) -> bool:
        """Whether the figure describes a firm, a fund or a foundation (ADR-0022 §7)."""
        return self.amount_kind in ENTITY_SCALE_AMOUNT_KINDS

    @property
    def has_period(self) -> bool:
        return self.period_start is not None or self.period_end is not None


def financial_detail(
    *,
    subtype: FinancialRecordSubtype,
    entity_name: str,
    amount_kind: AmountKind | None = None,
    amount_precision: AmountPrecision = AmountPrecision.undisclosed,
    amount_minor_units: int | None = None,
    currency: str | None = None,
    band_low: int | None = None,
    band_high: int | None = None,
    quantity: Decimal | None = None,
    quantity_unit: str | None = None,
    as_of_date: date | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    personal_bridge_supported: bool = False,
    personal_bridge_basis: str | None = None,
    joint_instrument: bool = False,
) -> FinancialRecordDetail:
    """Build a detail with the entity key derived rather than supplied."""
    return FinancialRecordDetail(
        subtype=subtype,
        entity_name=entity_name,
        entity_key=normalize_organization_key(entity_name),
        amount_kind=amount_kind,
        amount_precision=amount_precision,
        amount_minor_units=amount_minor_units,
        currency=currency,
        band_low=band_low,
        band_high=band_high,
        quantity=quantity,
        quantity_unit=quantity_unit,
        as_of_date=as_of_date,
        period_start=period_start,
        period_end=period_end,
        personal_bridge_supported=personal_bridge_supported,
        personal_bridge_basis=personal_bridge_basis,
        joint_instrument=joint_instrument,
    )


__all__ = [
    "AMOUNTLESS_SUBTYPES",
    "ANY_AMOUNT_KIND",
    "BRIDGEABLE_AMOUNT_KINDS",
    "ENTITY_SCALE_AMOUNT_KINDS",
    "SUBTYPE_AMOUNT_KINDS",
    "AmountKind",
    "AmountPrecision",
    "FinancialRecordDetail",
    "FinancialRecordSubtype",
    "financial_detail",
]
