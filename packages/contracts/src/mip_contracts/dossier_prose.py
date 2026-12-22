"""Dossier prose payloads (Tech §6 job 3, Phase 3 step 3.1).

The first LLM-authored prose in the system, and therefore the first place F7.6 has to hold
against a model rather than against a template: *every declarative sentence maps to a slot
or to an attributed quote; open slots may be mentioned, never filled.*

The request carries resolved slots as a typed row rather than a loose mapping, for the same
reason every other llm payload is typed (Architecture B.3): the producer decides what a
model is shown, and a ``dict`` lets a field arrive by accident. Contact points and attributed
context can reach this request only after another component has admitted them into a resolved
slot or the gated narrative; this type has no unreviewed side channel (F9.6, F9.10).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .enums import SlotState
from .ids import HouseholdId


class ResolvedSlotRow(BaseModel):
    """One resolved slot as the prose producer sees it."""

    model_config = ConfigDict(extra="forbid")

    name: str
    state: SlotState
    claim: str = ""
    source: str = ""
    #: ISO date or "" — the producer never invents one.
    date: str = ""


class ProseSentence(BaseModel):
    """One declarative sentence and the slots it grounds on.

    ``slot_names`` is not decoration: the assembler checks every name against the
    household's resolved slots before the sentence is allowed into a document, and a
    sentence naming nothing is a hallucination by definition (F7.6).
    """

    model_config = ConfigDict(extra="forbid")

    text: str
    slot_names: list[str] = Field(default_factory=list)


class DossierProseOutput(BaseModel):
    """Output from the ``dossier_prose`` task."""

    model_config = ConfigDict(extra="forbid")

    sentences: list[ProseSentence] = Field(default_factory=list)


class DossierProseRequest(BaseModel):
    """Input payload for the short version.

    ``gated_narrative`` is the research narrative that has already passed the research
    review gate — quarantined narrative the prose may draw on, never raw model output
    (F3.17).
    """

    model_config = ConfigDict(extra="forbid")

    household: HouseholdId
    resolved_slots: list[ResolvedSlotRow] = Field(default_factory=list)
    gated_narrative: str | None = None


__all__ = [
    "DossierProseOutput",
    "DossierProseRequest",
    "ProseSentence",
    "ResolvedSlotRow",
]
