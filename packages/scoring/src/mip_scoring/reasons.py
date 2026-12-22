"""Reason codes — a hard output, not a debug view (F4.6).

Every code emitted here must exist in the ``contracts`` reason-code registry, and the
plain-language phrase comes from the registry rather than from a string literal in this
file. That is what gives the reviewer loop a stable vocabulary to tune against (F8.6): a
phrase changes in config, and every dossier that ever printed the code changes with it.

Emitting a code that is not in the registry is a configuration error, raised loudly. A
silently-dropped reason is an unexplained score, and explainability is mandatory.
"""

from __future__ import annotations

from mip_contracts.config import ReasonCodeSpec
from mip_contracts.domain import ReasonCode
from mip_contracts.errors import ConfigError


class ReasonCodeRegistry:
    """The registry as a lookup. Config data in, typed reasons out."""

    def __init__(self, specs: list[ReasonCodeSpec] | tuple[ReasonCodeSpec, ...]) -> None:
        self._phrases = {spec.code: spec.phrase for spec in specs}

    def __contains__(self, code: str) -> bool:
        return code in self._phrases

    def make(self, code: str, contribution: float | None = None) -> ReasonCode:
        try:
            phrase = self._phrases[code]
        except KeyError:
            raise ConfigError(
                f"reason code {code!r} is not in the configured registry; reason codes are "
                "a hard output and their phrases are config, never string literals (F4.6)"
            ) from None
        return ReasonCode(code=code, phrase=phrase, contribution=contribution)


__all__ = ["ReasonCodeRegistry"]
