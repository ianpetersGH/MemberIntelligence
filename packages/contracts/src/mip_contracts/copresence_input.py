"""The co-presence *input* contract (issue #450 S5, hand-off to #623/#446).

This is not the RFID gate and not the algorithm. :mod:`mip_graph.copresence` already
implements congestion normalisation, the persistence floor and cross-season weighting
against :class:`mip_graph.inputs.GraphInputs`; that stays exactly as it is. What is
missing is the boundary a *live scan feed* would have to satisfy to hand data to that
algorithm at all, and today's synthetic corpora build ``GraphInputs`` by hand instead of
through any stated contract — which means nothing has ever proven a real feed's shape
against the algorithm's expectations.

``CoPresenceCorpus`` is that boundary. It is deliberately inert: constructing one, even
a ``label="live"`` one, writes nothing and flips no gate. Phase 9.3 (#623) still owns
whether ``access_rfid`` is active, whether all four gates are affirmative, and whether the
store will accept a production-scoped write. A ``live`` corpus that reaches
:func:`mip_graph.inputs.graph_inputs_from_copresence_corpus` today still produces
fixture-scope edges only, because scope is the caller's to assert
(``test_a_fixture_scope_rebuild_stays_fixture_scoped_even_with_every_gate_open``,
Phase-8.6-Requirements-Trace P86-29) and this module does not touch that assertion.

Two failure modes this contract exists to name rather than leave implicit:

* **One underlying event, one credit.** A live feed can retransmit the same physical
  scan — a retry, a duplicate export window — under a fresh ``revision_ref``. Two
  ``CoPresenceScanRecord`` rows with the same ``scan_key`` describe one event, not two;
  the adapter collapses them before the algorithm ever sees a bucket to double-count.
* **Sharing is not identity.** A resolvable medium still is not evidence about a person
  when it is transferable (a guest card, a loaner, a household pass): the record is
  known, sharing means the *medium* is not the *person*, and F5.4 already treats an
  unresolved-and-refused medium as a missing edge rather than a wrong one. This contract
  makes that refusal an explicit, source-supplied fact (``transferable``) rather than a
  string-marker guess made after the fact.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from .ids import PersonId
from .timeutil import require_aware

AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
NonBlank = Annotated[str, Field(min_length=1)]

#: A ``source_contract_ref`` a fixture corpus may not carry. Real integrations are named
#: by capability id (``access_rfid``, ``patron_crm``, ``retail``); a fixture corpus asserting
#: one of those would silently look like real source access to anything reading the label
#: alone, which is exactly the confusion #623's gates exist to prevent upstream of.
_REAL_LOOKING_PREFIXES: tuple[str, ...] = ("access", "patron_crm", "retail", "vendor:")

#: What a fixture corpus is allowed to name instead: itself.
_FIXTURE_PREFIX = "fixture:"


class CoPresenceScanRecord(BaseModel):
    """One raw scan event as a source hands it over — a row, not yet an edge.

    ``timestamp_precision_seconds`` says how coarse the source's own clock is (some
    gate readers round to the minute); it travels with the record because the engine's
    bucket window (:data:`mip_contracts.config.GraphConfig.copresence_window_seconds`)
    has to be wider than the source's own rounding for a bucket to mean anything, and a
    record that cannot state its precision cannot be checked against that.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    scan_key: NonBlank
    media_key: NonBlank
    location_key: NonBlank
    occurred_at: AwareDatetime
    revision_ref: NonBlank
    timestamp_precision_seconds: int = Field(ge=0)


class CoPresenceMediaResolution(BaseModel):
    """A source's own claim about one medium: whose it is, and whether it travels.

    ``transferable`` is the source's assertion, not a string-marker heuristic — a guest
    card, a loaner, a household pass. A transferable medium is dropped by the adapter
    before :func:`mip_graph.copresence.resolve_media` ever runs, and is counted rather
    than silently folded into "unresolved".
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    media_key: NonBlank
    person_id: PersonId | None = None
    transferable: bool = False
    resolution_basis: NonBlank

    @model_validator(mode="after")
    def _transferable_media_names_no_person(self) -> CoPresenceMediaResolution:
        if self.transferable and self.person_id is not None:
            raise ValueError(
                "a transferable medium is not evidence about a person; it cannot also "
                "carry a person_id (F5.4)"
            )
        return self


class CoPresenceCorpus(BaseModel):
    """A labelled batch of scan records and the media resolutions behind them.

    ``label`` is the whole point: ``"fixture"`` and ``"live"`` are not decoration, they
    are what the validators below check the rest of the corpus against, and what a
    reader of stored evidence checks provenance against later. A corpus is never
    unlabelled.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: Literal["fixture", "live"]
    source_contract_ref: NonBlank | None = None
    retention_depth_days: int | None = Field(default=None, ge=1)
    records: tuple[CoPresenceScanRecord, ...] = ()
    resolutions: tuple[CoPresenceMediaResolution, ...] = ()

    @model_validator(mode="after")
    def _live_names_its_source(self) -> CoPresenceCorpus:
        if self.label == "live" and self.source_contract_ref is None:
            raise ValueError(
                "a live corpus must name the source contract it came from "
                "(source_contract_ref); #623 owns whether that source is actually "
                "reachable, but this contract cannot claim liveness anonymously"
            )
        return self

    @model_validator(mode="after")
    def _fixture_does_not_impersonate_a_source(self) -> CoPresenceCorpus:
        if self.label == "fixture" and self.source_contract_ref is not None:
            ref = self.source_contract_ref.casefold()
            if not ref.startswith(_FIXTURE_PREFIX) and any(
                ref.startswith(prefix) for prefix in _REAL_LOOKING_PREFIXES
            ):
                raise ValueError(
                    f"a fixture corpus refuses a real-looking source_contract_ref "
                    f"({self.source_contract_ref!r}); use a 'fixture:' prefix or leave "
                    "it unset"
                )
        return self

    @model_validator(mode="after")
    def _resolutions_name_each_medium_once(self) -> CoPresenceCorpus:
        seen: set[str] = set()
        for resolution in self.resolutions:
            if resolution.media_key in seen:
                raise ValueError(
                    f"medium {resolution.media_key!r} is resolved more than once in "
                    "one corpus; a medium has exactly one current resolution"
                )
            seen.add(resolution.media_key)
        return self


__all__ = [
    "CoPresenceCorpus",
    "CoPresenceMediaResolution",
    "CoPresenceScanRecord",
]
