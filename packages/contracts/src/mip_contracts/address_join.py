"""Versioned, irreversible address join keys (Phase 5 follow-up F1).

A join key is how entity resolution decides that two sources describe the same parcel
without comparing typography.  This module is the one contract every adapter uses to
derive one, so the DOS, parcel and deed sources agree byte-for-byte.  The version is
deliberately embedded in the stored key: an old digest made with unknown normalization
must never silently corroborate a current route.

The key is a *join* device, not a privacy device.  Since ADR-0029 (issue #589) the
plaintext address is stored beside it on the deed row and rendered from there; the hash
stays because it is what the cross-source joins are written against.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable

from pydantic import ConfigDict, RootModel, field_validator

ADDRESS_JOIN_KEY_VERSION = "mip-address-v1"
_KEY = re.compile(rf"^{ADDRESS_JOIN_KEY_VERSION}:[0-9a-f]{{64}}$")
_TOKEN = re.compile(r"[a-z0-9]+")
_SYNONYMS = {
    "street": "st",
    "road": "rd",
    "avenue": "ave",
    "drive": "dr",
    "lane": "ln",
    "court": "ct",
    "place": "pl",
    "boulevard": "blvd",
    "terrace": "ter",
    "highway": "hwy",
    "apartment": "apt",
    "suite": "ste",
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
}
# ASSUMPTION(Phase 5 follow-up F1): territory parcel feeds do not supply a situs state while
# registry rows do. State is therefore excluded from v1's local-address join identity; this
# deployment only joins its configured local geography, and city/ZIP remain in the key.
_STATE_ABBREVIATIONS = frozenset(
    {
        "al",
        "ak",
        "az",
        "ar",
        "ca",
        "co",
        "ct",
        "de",
        "fl",
        "ga",
        "hi",
        "id",
        "il",
        "in",
        "ia",
        "ks",
        "ky",
        "la",
        "me",
        "md",
        "ma",
        "mi",
        "mn",
        "ms",
        "mo",
        "mt",
        "ne",
        "nv",
        "nh",
        "nj",
        "nm",
        "ny",
        "nc",
        "nd",
        "oh",
        "ok",
        "or",
        "pa",
        "ri",
        "sc",
        "sd",
        "tn",
        "tx",
        "ut",
        "vt",
        "va",
        "wa",
        "wv",
        "wi",
        "wy",
    }
)


class AddressJoinKey(RootModel[str]):
    """A serialisable key whose algorithm/version is part of its value."""

    model_config = ConfigDict(frozen=True)

    @field_validator("root")
    @classmethod
    def _versioned_sha256(cls, value: str) -> str:
        if not _KEY.fullmatch(value):
            raise ValueError(
                "address join keys must include the supported algorithm/version and SHA-256 digest"
            )
        return value

    @classmethod
    def from_parts(cls, *parts: str | None) -> AddressJoinKey | None:
        normalized = normalize_address(*parts)
        if not normalized:
            return None
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        return cls.model_validate(f"{ADDRESS_JOIN_KEY_VERSION}:{digest}")

    def __str__(self) -> str:
        return self.root


def normalize_address(*parts: str | None) -> str:
    """Canonicalise only long enough to derive a join key; never return it to a render."""
    tokens = _TOKEN.findall(" ".join(part or "" for part in parts).casefold())
    return " ".join(
        _SYNONYMS.get(token, token) for token in tokens if token not in _STATE_ABBREVIATIONS
    )


def address_join_key(*parts: str | None) -> str | None:
    """Return the durable string form, or ``None`` for an empty address."""
    key = AddressJoinKey.from_parts(*parts)
    return str(key) if key is not None else None


def is_address_join_key(value: object) -> bool:
    try:
        AddressJoinKey.model_validate(value)
    except (TypeError, ValueError):
        return False
    return True


def address_join_key_from_parts(parts: Iterable[str | None]) -> str | None:
    """Sequence-friendly adapter helper; the public key algorithm remains one function."""
    return address_join_key(*tuple(parts))


__all__ = [
    "ADDRESS_JOIN_KEY_VERSION",
    "AddressJoinKey",
    "address_join_key",
    "address_join_key_from_parts",
    "is_address_join_key",
    "normalize_address",
]
