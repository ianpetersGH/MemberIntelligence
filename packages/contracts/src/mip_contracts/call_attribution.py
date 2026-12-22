"""Bind provider-call telemetry to the operation that caused it (issue #103).

``call_log`` records what every provider call cost. Its only correlation column used to be
``evaluation_run_id`` — the workbench spine — so a call made by a normal ``mip run``
recorded its price and nothing about what it bought. Aggregate spend was answerable; "what
did this household's deep pass cost" was not.

The seam is duck-typed, like :func:`mip_research.transaction.research_transaction` and
:func:`mip_llm.calllog.sink_for_store` before it, and for the same reason: ``research`` and
``gates`` depend on ``contracts`` and nothing else (Architecture E.1), so neither can name
:class:`mip_llm.MipLLMService`. It lives here because it is the one thing two components
and the store must agree on. A service without the capability is not an error — the calls
simply stay unattributed, exactly as they were before.

The scope must open **before** the provider call, not after an answer arrives. A refusal,
an outage and an exhausted schema budget each cost money and each lands a ``call_log`` row,
and none of them ever produces a persisted ``research_run``. Stamping at dispatch is what
keeps that spend attributable; it is also why the durable ``research_run_id`` column is a
correlation id rather than a foreign key.

The render half (issue #186) is the same seam with the opposite ordering. ``gates`` is only
asked to review a render whose row ``assembler`` has already committed and moved to
``review_pending``, so the parent exists before the money is spent and
``call_log.render_id`` *is* an enforced foreign key. Two scopes rather than one method with
two arguments: a render review has no research run and a research pass has no render, so a
single call taking both would advertise a pairing no call site can supply.

``dossier_prose`` is deliberately absent from the render half. That call happens before the
draft is created, so there is no render to point at — it is attributed to the research run
it summarises through :func:`attributed_calls`, exactly like a producer call.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

#: The optional method an ``LLMService`` implementation exposes to accept a parent run.
CALL_ATTRIBUTION_SCOPE = "attributed_to_research_run"

#: The optional method an ``LLMService`` implementation exposes to accept a parent render.
RENDER_ATTRIBUTION_SCOPE = "attributed_to_render"


def supports_call_attribution(llm: object) -> bool:
    return callable(getattr(llm, CALL_ATTRIBUTION_SCOPE, None))


def supports_render_attribution(llm: object) -> bool:
    return callable(getattr(llm, RENDER_ATTRIBUTION_SCOPE, None))


@contextmanager
def attributed_calls(llm: object, run_id: object) -> Iterator[bool]:
    """Bracket the provider calls belonging to ``run_id``.

    Yields whether the attribution actually took effect, so a caller can assert the
    correlation it got rather than assume one.
    """
    scope = getattr(llm, CALL_ATTRIBUTION_SCOPE, None)
    if callable(scope):
        with scope(run_id):
            yield True
        return
    yield False


@contextmanager
def attributed_render_calls(llm: object, render_id: object) -> Iterator[bool]:
    """Bracket the provider calls belonging to ``render_id``.

    Same shape and same optionality as :func:`attributed_calls`; the difference is which
    parent the row carries, and that this one lands in a column with a real foreign key
    behind it because the render row is committed before the reviewer is called.
    """
    scope = getattr(llm, RENDER_ATTRIBUTION_SCOPE, None)
    if callable(scope):
        with scope(render_id):
            yield True
        return
    yield False


__all__ = [
    "CALL_ATTRIBUTION_SCOPE",
    "RENDER_ATTRIBUTION_SCOPE",
    "attributed_calls",
    "attributed_render_calls",
    "supports_call_attribution",
    "supports_render_attribution",
]
