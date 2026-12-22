"""The Stage-1 light score — a pseudo-connector over resolved factors (Architecture B.7).

Architecture B.7 puts this here rather than in ``llm`` or ``scoring`` and says why: it is
"the Stage-1 **light score** LLM screen as a pseudo-connector stage function calling
``llm.complete(light_score, …)`` over *resolved factors only*". So ``enrichment`` owns the
prompt and the batching; ``llm`` owns routing, the frozen output schema and the cost log;
``scoring`` consumes the feature and knows nothing about how it was produced.

Three rules shape everything below.

**Resolved factors only.** :func:`factors_for` reads the snapshot's slots and drops every
UNKNOWN one before the payload is built — and
:class:`~mip_contracts.light_score.LightScoreFactor` then refuses UNKNOWN a second time, at
the type. A screen that could see what is missing is a screen that could punish it, and
"the most likely bug in the whole system" is exactly the one where an absent value quietly
becomes a zero (F2.6, FR8).

**No raw PII, structurally.** The payload has no free-text field: not a name, not a label,
not a municipality, not a fact body, not a URL. What travels is slot names from the frozen
inventory, families, states, weights, month-precision dates and an opaque household id.
This is the pass that runs over 100% of the pool, so it is the pass that must be incapable
of leaking rather than merely careful (Tech tenet 2 — the pipeline runs on owned hardware
and PII stays home).

**Fail closed.** A refusal, an outage or a reply that does not validate against the frozen
schema yields *no feature* for that batch. It never yields a zero, a default, or a guess:
``scoring`` reading "0.0 signal" because a model timed out would be the same bug in a
different coat. The cost of the failed attempt is still reported — money spent is money
spent (Architecture B.3).

**Local lane.** Tech §1's hardware note routes this pass to a local Ollama model. Nothing
here names a model, a vendor or a base URL: the chain is a ``routing:`` row and the swap is
one config line, exactly as the note promises.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from mip_contracts.domain import HouseholdSnapshot, Slot
from mip_contracts.enums import LightScoreVerdict, TaskKind
from mip_contracts.errors import LLMError
from mip_contracts.light_score import (
    RESOLVED_STATES,
    LightScoreFactor,
    LightScoreOutput,
    LightScorePayload,
    LightScoreRecord,
    LightScoreRow,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

#: Households per ``llm.complete`` call. Batched because the economics are the point: this
#: pass runs pool-wide and wants to cost pennies per hundred records (Phase 2 §3).
DEFAULT_BATCH_SIZE = 25

#: Output ceiling for one batch. Bounded like every other pass — no unbounded loops (F3.14).
DEFAULT_MAX_TOKENS = 2_000

PROMPT_VERSION = "light-score-v1"

_SYSTEM = (
    "You are a screening step in a membership-intelligence pipeline. You are shown, for "
    "each household, the SHAPE of what has already been resolved about it from public "
    "deterministic sources: which signal slots resolved, in which families, how they were "
    "resolved, and how recently. You are shown no names, no addresses, no employers and no "
    "narrative, and you must not ask for any.\n\n"
    "Answer one question per household: is there any capacity or affinity signal here worth "
    "advancing to a paid research stage?\n\n"
    "Rules you must not break:\n"
    "1. An ABSENT slot means a complete source checked and found nothing. It is a fact "
    "about coverage, not a judgement about the household. Never treat it as a negative.\n"
    "2. Slots you were not shown are UNKNOWN, not empty. A thin picture means low "
    "confidence, never a low opinion — say 'hold', which defers; it does not reject.\n"
    "3. Judge only what you were given. Do not infer identity, wealth, politics, or "
    "anything else about any person.\n"
    "4. Answer for every household you were given, once each, using the id you were given."
)


@dataclass(frozen=True)
class LightScorePrompt:
    """The handover shape for ``llm.complete(prompt=…)``.

    Structural rather than imported: ``enrichment`` depends on ``contracts`` and nothing
    else (Architecture E.1), and ``llm`` reads ``.system`` / ``.user`` off whatever it is
    handed — the same seam ``research`` uses for the `12` prompts.
    """

    system: str
    user: str
    version: str = PROMPT_VERSION


# --------------------------------------------------------------------------------------
# Payload construction — the resolved-only, PII-free half
# --------------------------------------------------------------------------------------


def _weights(inventory: tuple[SlotSpec, ...]) -> dict[str, SlotSpec]:
    return {spec.slot_name: spec for spec in inventory}


def is_resolved(slot: Slot) -> bool:
    """A slot the screen may see. UNKNOWN and inapplicable slots are not."""
    return slot.applicable and slot.state in RESOLVED_STATES


def factors_for(
    snapshot: HouseholdSnapshot,
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> tuple[LightScoreFactor, ...]:
    """The resolved slots of one household, as structure.

    A slot the inventory does not declare is skipped rather than guessed at: the inventory
    is the closed vocabulary this payload is allowed to speak (Architecture E.10).
    """
    specs = _weights(inventory)
    factors: list[LightScoreFactor] = []
    for slot in snapshot.slots:
        if not is_resolved(slot):
            continue
        spec = specs.get(slot.slot_name)
        if spec is None:
            continue
        factors.append(
            LightScoreFactor(
                slot_name=slot.slot_name,
                family=slot.family,
                state=slot.state,
                value_weight=spec.value_weight,
                confidence=_confidence_of(snapshot, slot),
                as_of_month=LightScoreFactor.month_of(slot.as_of.date() if slot.as_of else None),
                resolved_by=slot.resolved_by,
                source_kind=_source_kind_of(snapshot, slot),
            )
        )
    return tuple(sorted(factors, key=lambda item: item.slot_name))


def _resolving_fact(snapshot: HouseholdSnapshot, slot: Slot) -> Any:
    if slot.fact_ref is None:
        return None
    for fact in snapshot.facts:
        if fact.fact_id == slot.fact_ref:
            return fact
    return None


def _confidence_of(snapshot: HouseholdSnapshot, slot: Slot) -> float:
    fact = _resolving_fact(snapshot, slot)
    return float(fact.confidence) if fact is not None else 0.5


def _source_kind_of(snapshot: HouseholdSnapshot, slot: Slot) -> Any:
    fact = _resolving_fact(snapshot, slot)
    return fact.source_kind if fact is not None else None


def record_for(
    snapshot: HouseholdSnapshot,
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
) -> LightScoreRecord:
    """One household as the screen sees it: an opaque id, its resolved factors, a count."""
    applicable = sum(1 for slot in snapshot.slots if slot.applicable)
    return LightScoreRecord(
        household_id=snapshot.household_id,
        factors=factors_for(snapshot, inventory=inventory),
        applicable_slots=applicable,
    )


def payload_for(
    snapshots: list[HouseholdSnapshot],
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> LightScorePayload:
    return LightScorePayload(
        records=tuple(record_for(snap, inventory=inventory) for snap in snapshots),
        max_tokens=max_tokens,
        prompt_version=PROMPT_VERSION,
    )


def render_prompt(payload: LightScorePayload) -> LightScorePrompt:
    """Render the batch. ``enrichment`` owns this content; ``llm`` owns no prompt content.

    The user block is generated *from the payload model*, never from the snapshot, so there
    is exactly one path by which anything reaches the wire and it runs through a type with
    no free-text field on it.
    """
    lines: list[str] = []
    for record in payload.records:
        lines.append(
            f"household {record.household_id} ({len(record.factors)} of "
            f"{record.applicable_slots} applicable slots resolved)"
        )
        if not record.factors:
            lines.append("  - no slots resolved yet")
            continue
        for factor in record.factors:
            bits = [
                f"slot={factor.slot_name}",
                f"family={factor.family.value}",
                f"state={factor.state.value}",
                f"weight={factor.value_weight:g}",
                f"confidence={factor.confidence:g}",
            ]
            if factor.as_of_month:
                bits.append(f"as_of={factor.as_of_month}")
            if factor.resolved_by is not None:
                bits.append(f"resolved_by={factor.resolved_by.value}")
            if factor.source_kind is not None:
                bits.append(f"source_kind={factor.source_kind.value}")
            lines.append("  - " + " ".join(bits))
    body = "\n".join(lines)
    return LightScorePrompt(
        system=_SYSTEM,
        user=(
            f"Screen the following {len(payload.records)} household(s). "
            "Return one row for each, keyed by the id shown.\n\n" + body
        ),
    )


# --------------------------------------------------------------------------------------
# The screen
# --------------------------------------------------------------------------------------


@dataclass
class LightScoreReport:
    """What one screening pass did. ``rows`` holds the feature; failures hold the truth."""

    rows: dict[str, LightScoreRow] = field(default_factory=dict)
    cost: Decimal = Decimal(0)
    calls: int = 0
    batches: int = 0
    #: ``(reason, note)`` per batch that produced nothing. A failed batch is missing data,
    #: never a zero.
    failures: list[tuple[str, str]] = field(default_factory=list)
    model: str | None = None

    def feature_for(self, household_id: str) -> float | None:
        row = self.rows.get(str(household_id))
        return row.signal_strength if row is not None else None


@dataclass
class LightScoreScreen:
    """Batched ``llm.complete(light_score, …)`` over resolved factors.

    ``llm`` arrives protocol-shaped from the composition root; this component may not import
    ``mip_llm`` (Architecture E.1) and does not.
    """

    llm: Any
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY
    batch_size: int = DEFAULT_BATCH_SIZE
    max_tokens: int = DEFAULT_MAX_TOKENS

    def screen(self, snapshots: list[HouseholdSnapshot]) -> LightScoreReport:
        report = LightScoreReport()
        size = max(1, int(self.batch_size))
        for start in range(0, len(snapshots), size):
            self._screen_batch(snapshots[start : start + size], report)
        return report

    # -- one batch -----------------------------------------------------------------------

    def _screen_batch(self, batch: list[HouseholdSnapshot], report: LightScoreReport) -> None:
        if not batch:
            return
        payload = payload_for(batch, inventory=self.inventory, max_tokens=self.max_tokens)
        report.batches += 1
        before = self._call_mark()

        try:
            output = self._complete(payload)
        except LLMError as failure:
            # Fail closed. No rows, no default, no zero — and the spend is still counted.
            self._absorb_cost(before, report)
            report.failures.append((type(failure).__name__, str(failure)))
            return
        self._absorb_cost(before, report)

        asked = set(payload.household_ids())
        for row in output.scores:
            if row.household_id not in asked:
                # A row for a household we did not ask about is a hallucinated record.
                report.failures.append(
                    ("unasked_household", f"reply carried an unrequested id {row.household_id!r}")
                )
                continue
            report.rows[row.household_id] = row
        missing = sorted(asked - {row.household_id for row in output.scores})
        if missing:
            report.failures.append(
                ("missing_rows", f"reply omitted {len(missing)} of {len(asked)} household(s)")
            )

    def _complete(self, payload: LightScorePayload) -> LightScoreOutput:
        return self.llm.complete(
            TaskKind.light_score,
            payload,
            LightScoreOutput,
            prompt=render_prompt(payload),
        )

    # -- cost ----------------------------------------------------------------------------

    def _call_log(self) -> list[Any]:
        try:
            return list(self.llm.cost_report().calls)
        except Exception:  # pragma: no cover - a cost report must never fail a pass
            return []

    def _call_mark(self) -> int:
        return len(self._call_log())

    def _absorb_cost(self, mark: int, report: LightScoreReport) -> None:
        """Cost per call, read off ``llm``'s own log — including the calls that failed.

        Phase 2 step 2.7 AC: cost logged per call. ``llm`` writes one ``CallLogEntry`` per
        *provider* call, so a batch that burned three schema-repair attempts reports three
        calls and all three prices.
        """
        entries = self._call_log()[mark:]
        report.calls += len(entries)
        report.cost += sum((Decimal(str(entry.cost)) for entry in entries), Decimal(0))
        if entries:
            report.model = str(entries[-1].model)


def verdict_of(report: LightScoreReport, household_id: Any) -> LightScoreVerdict | None:
    row = report.rows.get(str(household_id))
    return row.verdict if row is not None else None


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_TOKENS",
    "PROMPT_VERSION",
    "LightScorePrompt",
    "LightScoreReport",
    "LightScoreScreen",
    "factors_for",
    "is_resolved",
    "payload_for",
    "record_for",
    "render_prompt",
    "verdict_of",
]
