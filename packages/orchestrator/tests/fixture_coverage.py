"""An ``assemble_dossier`` that drifts the coverage panel, named as a config entry point.

Review found the production bridge building its ``RenderContext`` without a ``score``,
which left every score-dependent coverage check in the render gate dead in production while
passing in unit tests that constructed the context by hand. Overriding the assembler here —
rather than the gate — is what makes the resulting test exercise the *real* gate over the
*real* bridge wiring.
"""

from __future__ import annotations

from typing import Any

import mip_assembler
from mip_contracts.enums import SlotState


def drifting_assemble_dossier(*args: Any, **kwargs: Any) -> Any:
    """Assemble normally, then flip one resolved segment to UNKNOWN.

    The panel's weighted completeness no longer equals the attached ``ScoreRow`` — the exact
    drift ``assert_render_sentence_values_match`` exists to reject.
    """
    doc = mip_assembler.assemble_dossier(*args, **kwargs)
    sections = []
    for section in doc.sections:
        if section.coverage is None:
            sections.append(section)
            continue
        segments = list(section.coverage.segments)
        for index, segment in enumerate(segments):
            if segment.state is not SlotState.UNKNOWN:
                segments[index] = segment.model_copy(update={"state": SlotState.UNKNOWN})
                break
        else:  # pragma: no cover - the golden household always has a resolved slot
            raise AssertionError("no resolved segment to drift; fixture assumption broken")
        sections.append(
            section.model_copy(
                update={"coverage": section.coverage.model_copy(update={"segments": segments})}
            )
        )
    return doc.model_copy(update={"sections": sections})


__all__ = ["drifting_assemble_dossier"]
