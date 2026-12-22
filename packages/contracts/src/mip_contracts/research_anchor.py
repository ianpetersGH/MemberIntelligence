"""Research anchor contracts and helpers (issue #429, spec §5, §6).

Authority: the operator's 2026-09-02 rulings recorded in docs/decisions/LOG.md:
- Spouse name is an allowed anchor alongside town and employer.
- A street address is the fourth anchor class (ADR-0029, issue #589, 2026-09-07).
- Fully automatic: anchors flow into the hinted re-run with no review worksheet.
- Retrieval pages are cited as supporting evidence after double confirmation.

Conventions:
- Effective anchor set: For a profile and a class, the effective value is the most
  recently recorded row of that class that no other row supersedes.
- Withdrawal convention: To withdraw an anchor with no replacement, append a
  superseding row with the same class whose value is the profile's current seed
  value for that class (for spouse_name and occupation_hint, that means the
  withdrawal is a new row of origin operator carrying the literal value 'none',
  which effective_anchors maps to absence and the seed builder maps to None).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import date
from enum import StrEnum
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from mip_contracts.contact import ContactKind, normalize_contact
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.privacy import validate_municipality
from mip_contracts.timeutil import utc_today

_ANCHOR_ID_RE = re.compile(r"^anchor-[0-9a-f]{24}$")


class AnchorClass(StrEnum):
    municipality = "municipality"
    occupation_hint = "occupation_hint"
    spouse_name = "spouse_name"
    street_address = "street_address"
    phone = "phone"
    email = "email"
    birth_date = "birth_date"
    alias = "alias"


class AnchorOrigin(StrEnum):
    operator = "operator"
    retrieval = "retrieval"
    first_party = "first_party"


def derive_anchor_id(
    profile_id: str,
    anchor_class: AnchorClass | str,
    anchor_value_norm: str,
    origin_ref: str,
) -> str:
    """Derive deterministic anchor_id from (profile_id, class, value_norm, origin_ref)."""
    class_str = anchor_class.value if isinstance(anchor_class, AnchorClass) else str(anchor_class)
    # Encode the tuple structurally. A delimiter join is ambiguous when a free-text
    # field itself contains the delimiter (``x:y`` + ``z`` versus ``x`` + ``y:z``).
    payload = json.dumps(
        [str(profile_id), class_str, anchor_value_norm, origin_ref],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"anchor-{digest}"


class ResearchAnchor(BaseModel):
    """An immutable hint for identity resolution (issue #429 spec §5, §6)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    anchor_id: str = Field(pattern=r"^anchor-[0-9a-f]{24}$")
    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    anchor_class: AnchorClass
    anchor_value: str
    label: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        exclude_if=lambda value: value is None,
    )
    origin: AnchorOrigin
    origin_ref: str
    source_url: str | None = None
    source_date: date | None = None
    recorded_by: str
    recorded_at: AwareDatetime
    supersedes_anchor_id: str | None = None

    @property
    def anchor_value_norm(self) -> str:
        if self.is_withdrawal:
            return "none"
        if self.anchor_class in {AnchorClass.phone, AnchorClass.email}:
            return normalize_contact(ContactKind(self.anchor_class.value), self.anchor_value)
        return self.anchor_value.strip().lower()

    @property
    def is_withdrawal(self) -> bool:
        """Whether this row is the one permitted no-replacement withdrawal shape."""
        return self.anchor_value == "none" and self.supersedes_anchor_id is not None

    @model_validator(mode="before")
    @classmethod
    def _validate_before(cls, data: Any) -> Any:
        if isinstance(data, dict):
            # Normalise and validate anchor_id derivation if missing
            raw_value = data.get("anchor_value")
            norm_value = raw_value.strip().lower() if isinstance(raw_value, str) else ""
            profile_id = str(data.get("profile_id", ""))
            anchor_class = data.get("anchor_class", "")
            if (
                isinstance(raw_value, str)
                and raw_value == "none"
                and data.get("supersedes_anchor_id") is not None
            ):
                norm_value = "none"
            elif isinstance(raw_value, str) and str(anchor_class) in {
                AnchorClass.phone.value,
                AnchorClass.email.value,
            }:
                norm_value = normalize_contact(ContactKind(str(anchor_class)), raw_value)
            origin_ref = str(data.get("origin_ref", ""))
            derived = derive_anchor_id(profile_id, anchor_class, norm_value, origin_ref)

            provided_id = data.get("anchor_id")
            if not provided_id:
                data = dict(data)
                data["anchor_id"] = derived
            elif provided_id != derived:
                raise ValueError(
                    f"anchor_id mismatch: expected {derived} for "
                    f"({profile_id}, {anchor_class}, {norm_value}, {origin_ref}), "
                    f"got {provided_id}"
                )
        return data

    @model_validator(mode="after")
    def _validate_rails(self) -> ResearchAnchor:
        trimmed_val = self.anchor_value.strip()
        if not trimmed_val:
            raise ValueError("anchor_value cannot be empty")
        if len(self.anchor_value) > 120:
            raise ValueError(
                f"anchor_value length ({len(self.anchor_value)}) exceeds limit of 120 characters"
            )

        # origin_ref and recorded_by non-empty
        if not self.origin_ref.strip():
            raise ValueError("origin_ref cannot be empty")
        if not self.recorded_by.strip():
            raise ValueError("recorded_by cannot be empty")
        if self.supersedes_anchor_id == self.anchor_id:
            raise ValueError("a research anchor cannot supersede itself")

        # The literal ``none`` is a control value, not an ordinary hint. It is accepted
        # only in the exact operator-authored supersession shape from spec §5.
        if self.anchor_value_norm == "none":
            if not self.is_withdrawal or self.origin != AnchorOrigin.operator:
                raise ValueError(
                    "anchor value 'none' is permitted only as the exact literal on an "
                    "operator withdrawal that supersedes another anchor"
                )
        elif self.anchor_class == AnchorClass.municipality:
            validate_municipality(self.anchor_value, required=True)
        elif self.anchor_class == AnchorClass.spouse_name:
            if re.search(r"\d", self.anchor_value):
                raise ValueError(f"spouse_name anchor {self.anchor_value!r} cannot contain digits")
            tokens = [t for t in re.findall(r"[^\W\d_]+", self.anchor_value) if t]
            if len(tokens) < 2:
                raise ValueError(
                    f"spouse_name anchor {self.anchor_value!r} must contain at least two alphabetic tokens"
                )
        elif self.anchor_class in {AnchorClass.phone, AnchorClass.email}:
            normalize_contact(ContactKind(self.anchor_class.value), self.anchor_value)
        elif self.anchor_class is AnchorClass.birth_date:
            try:
                parsed = date.fromisoformat(self.anchor_value)
            except ValueError as error:
                raise ValueError("birth_date anchor must be an ISO date") from error
            if parsed > utc_today():
                raise ValueError("birth_date anchor cannot be in the future")
        elif self.anchor_class is AnchorClass.alias:
            tokens = re.findall(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*", self.anchor_value)
            if (
                not tokens
                or " ".join(tokens).casefold() != " ".join(self.anchor_value.split()).casefold()
            ):
                raise ValueError("alias anchor must be a bare given name or an alphabetic name")

        if self.label is not None:
            if self.anchor_class not in {AnchorClass.phone, AnchorClass.email}:
                raise ValueError("label is permitted only for phone and email anchors")
            if not self.label.strip():
                raise ValueError("anchor label cannot be blank")

        # Origin / source_url shape rule
        if self.origin == AnchorOrigin.operator:
            if self.source_url is not None:
                raise ValueError("operator origin must not carry source_url")
        else:
            if not self.source_url or not self.source_url.strip():
                raise ValueError(f"{self.origin.value} origin requires non-empty source_url")

        return self


def effective_anchors(rows: Iterable[ResearchAnchor]) -> dict[AnchorClass, ResearchAnchor]:
    """Derive the effective anchor set from an iterable of anchor rows.

    Picks the most recently recorded non-superseded row per class.
    A superseded row is ignored even if newer rows exist for other classes.
    The literal 'none' withdrawal value maps to absence (omitted from the returned dict).
    """
    rows_list = list(rows)
    superseded_ids = {r.supersedes_anchor_id for r in rows_list if r.supersedes_anchor_id}
    non_superseded = [r for r in rows_list if r.anchor_id not in superseded_ids]

    by_class: dict[AnchorClass, list[ResearchAnchor]] = {}
    for r in non_superseded:
        by_class.setdefault(r.anchor_class, []).append(r)

    effective: dict[AnchorClass, ResearchAnchor] = {}
    for cls, class_rows in by_class.items():
        latest = max(class_rows, key=lambda x: (x.recorded_at, x.anchor_id))
        if latest.anchor_value_norm != "none":
            effective[cls] = latest

    return effective


def anchor_digest(effective: Mapping[AnchorClass, ResearchAnchor]) -> str | None:
    """Compute 12-hex-character digest of the effective anchor values.

    Returns None when the effective set is empty.
    Pure function of canonical sorted (class, value_norm) pairs.
    """
    if not effective:
        return None
    pairs = [
        [cls.value, effective[cls].anchor_value_norm]
        for cls in sorted(effective.keys(), key=lambda c: c.value)
    ]
    canonical = json.dumps(pairs, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


__all__ = [
    "AnchorClass",
    "AnchorOrigin",
    "ResearchAnchor",
    "anchor_digest",
    "derive_anchor_id",
    "effective_anchors",
]
