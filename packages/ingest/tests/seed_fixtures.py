"""Seed documents and an adapter factory, shared by the inlet's tests.

Everything runs against ``InMemoryStore``, which is conformance-locked to the Postgres
store's invariant behaviour (Architecture E.3) — so "the seed path respects supersession"
is tested against the real rule, not against a permissive fake.
"""

from __future__ import annotations

from pathlib import Path

from mip_ingest import ManualSeedAdapter, Vault

#: MVP §5.1 verbatim, as an operator would type it.
SEED_YAML = """
person:
  name: "Jane Doe"
  spouse_name: "John Doe"
  municipality: "Brooklyn, NY"
  age_band: "40s"
  occupation_hint: "fintech founder"
  disambiguators: [has_children, frequent_visitor]
kind: candidate
facts:
  - slot: second_home_owner
    state: CONFIRMED
    note: "Mina mentioned they close on Alderbrook property in June"
    confidence: 0.7
notes: "free text — vaulted, never rendered, never leaves the box"
"""

MEMBER_YAML = """
person:
  name: "Pat Exemplar"
  municipality: "Alderbrook, NY"
  age_band: "50s"
kind: member
facts:
  - slot: capacity_band
    state: CONFIRMED
    confidence: 0.8
"""


def make_adapter(
    *paths: Path,
    vault_root: Path,
    **kwargs: object,
) -> ManualSeedAdapter:
    return ManualSeedAdapter(
        paths=list(paths),
        vault=Vault(vault_root),
        **kwargs,  # type: ignore[arg-type]
    )


__all__ = ["MEMBER_YAML", "SEED_YAML", "make_adapter"]
