"""Prompt rendering for the live bench — delegated, never copied.

``research`` owns prompt content (Architecture B.8): the `12` §2 system prompt, the §3 user
template and the prompt version that keys the research cache (F3.15). The bench renders it
through that component so a prompt tune lands on the bench the moment it lands in
production. A copy of the prompt in this directory would be a second source of truth for
the one input the whole system's quality rests on.

Consequence, stated rather than discovered: the **live** bench needs MVP step 5. The CI
bench — the same assertions over recorded fixtures — needs nothing and runs on every push.
"""

from __future__ import annotations

from typing import Any


def build_research_prompt(context: dict[str, Any]) -> list[dict[str, str]]:
    """Render the `12` prompt for one bench household as chat messages."""
    try:
        from mip_research.prompts import build_research_messages  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:  # pragma: no cover - operator-run path
        raise RuntimeError(
            "the live bench renders the `12` prompt through mip_research, which arrives at "
            "MVP step 5. Until then, run the recorded-fixture bench instead:\n"
            "    uv run pytest packages/gates/tests/test_bench.py"
        ) from exc

    return build_research_messages(context["vars"])
