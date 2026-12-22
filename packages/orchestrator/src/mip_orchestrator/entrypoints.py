"""Loading things by name (Architecture E.4).

The runner sequences stages it has never heard of. That is the entire design: the ladder
demonstrably changes shape — Stage 1.5 was inserted mid-spec — and a runner that imported
its stages would be rebuilt every time. So stages arrive as ``"module:callable"`` strings
from config, resolved here through :mod:`importlib`, and ``orchestrator`` keeps zero static
imports of any other component.

The same loader carries the rest of the composition: the store backend, the seed adapter,
the queue writer. One indirection, one place it lives.
"""

from __future__ import annotations

import importlib
from typing import Any

from mip_contracts.errors import ConfigError


class EntryPointError(ConfigError):
    """A configured entry point could not be loaded.

    A :class:`~mip_contracts.errors.ConfigError` rather than an ``ImportError``, because
    that is what it is: the config named something that is not there.
    """

    def __init__(self, reference: str, detail: str) -> None:
        super().__init__(f"could not load entry point {reference!r}: {detail}")
        self.reference = reference
        self.detail = detail


def parse_entrypoint(reference: str) -> tuple[str, str]:
    module, sep, attribute = reference.partition(":")
    if not sep or not module or not attribute:
        raise EntryPointError(reference, "expected the form 'module.path:callable'")
    return module, attribute


def load_entrypoint(reference: str) -> Any:
    """Import ``module`` and return ``attribute``.

    Missing modules and missing attributes are the same failure to a caller — the config
    named something that does not exist — so they raise the same error with different
    detail.
    """
    module_name, attribute = parse_entrypoint(reference)
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise EntryPointError(
            reference, f"module {module_name!r} is not importable: {exc}"
        ) from exc
    try:
        return getattr(module, attribute)
    except AttributeError as exc:
        raise EntryPointError(
            reference, f"module {module_name!r} has no attribute {attribute!r}"
        ) from exc


def try_load_entrypoint(reference: str) -> tuple[Any | None, EntryPointError | None]:
    """Load, or report why not. Never raises.

    Used where a *missing* component is an expected state rather than a misconfiguration —
    an MVP ladder naming stages whose components are still being built.
    """
    try:
        return load_entrypoint(reference), None
    except EntryPointError as exc:
        return None, exc


__all__ = ["EntryPointError", "load_entrypoint", "parse_entrypoint", "try_load_entrypoint"]
