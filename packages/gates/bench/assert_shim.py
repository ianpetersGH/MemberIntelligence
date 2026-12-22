"""``promptfoo`` python assert -> the production gate's assertion library.

This file is a *shim* and must stay one. It contains no rules: every judgement it returns
comes from :func:`mip_gates.bench.assert_research_payload`, which is the same call the
production research-review gate makes on a real run. If a rule ever appears in this file,
the bench and the gate have started to drift and Functional §8 has been broken.

promptfoo calls ``get_assert(output, context)`` and accepts ``{pass, score, reason}``.
"""

from __future__ import annotations

import json
from typing import Any

from mip_gates.bench import assert_research_payload


def get_assert(
    output: str | dict[str, Any], context: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return promptfoo's grading result for one model response."""
    payload = _as_payload(output)
    if payload is None:
        return {
            "pass": False,
            "score": 0.0,
            "reason": "output was not JSON; the `12` §4 contract is a JSON schema, and a "
            "response that is not JSON is not a research run",
        }

    reasons = assert_research_payload(payload)
    if not reasons:
        return {
            "pass": True,
            "score": 1.0,
            "reason": f"clean: {len(payload.get('claims') or [])} claim(s), no hard reject",
        }
    return {
        "pass": False,
        "score": 0.0,
        "reason": "; ".join(f"{reason.code}: {reason.detail}" for reason in reasons),
    }


def _as_payload(output: str | dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(output, dict):
        return output
    try:
        parsed = json.loads(output)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None
