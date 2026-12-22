"""Prompt *plumbing*. Not prompt content.

Architecture B.3: ``llm`` "explicitly does not own any prompt content — producers own their
prompts: ``research`` owns the `12` prompts, ``assembler`` owns dossier-prose prompts,
``gates`` owns review rubrics."

So the service never renders a research prompt. It accepts a :class:`RenderedPrompt` from
the caller (or from an injected :class:`PromptRenderer`), and contributes exactly one thing
of its own: the structured-output envelope, which is schema plumbing rather than content.
Asked to run a research task with no prompt available, the service raises
:class:`~mip_contracts.errors.NotInMVP` naming the component that owes it — it will not
invent the framing that keeps the pass inside policy (`12` §1).
"""

from __future__ import annotations

import json
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from mip_contracts.enums import TaskKind


class RenderedPrompt(BaseModel):
    """A prompt the *producer* rendered. ``llm`` transports it, nothing more."""

    model_config = ConfigDict(extra="forbid")

    system: str = ""
    user: str


@runtime_checkable
class PromptRenderer(Protocol):
    """Injected by the producing component (``research`` at MVP step 5)."""

    def __call__(self, task: TaskKind, payload: BaseModel) -> RenderedPrompt: ...


def schema_envelope(schema: dict[str, Any]) -> str:
    """The structured-output instruction ``llm`` owns (Tech §6: "structured output
    validated by ``pydantic``, retried on mismatch")."""
    return (
        "Return your answer as a single JSON object and nothing else — no prose before or "
        "after it, no markdown code fence. It must validate against this JSON Schema:\n"
        f"{json.dumps(schema, indent=2, sort_keys=True)}"
    )


def repair_envelope(detail: str) -> str:
    """The bounded-retry nudge. Names the failure; adds no content of its own."""
    return (
        "Your previous reply did not validate against the required JSON Schema:\n"
        f"{detail}\n"
        "Return the corrected JSON object only. Do not add, invent, or infer any content "
        "that was not already supported by your sources — fix the shape, not the facts."
    )


def with_envelope(prompt: RenderedPrompt, schema: dict[str, Any]) -> RenderedPrompt:
    return RenderedPrompt(system=prompt.system, user=f"{prompt.user}\n\n{schema_envelope(schema)}")


__all__ = [
    "PromptRenderer",
    "RenderedPrompt",
    "repair_envelope",
    "schema_envelope",
    "with_envelope",
]
