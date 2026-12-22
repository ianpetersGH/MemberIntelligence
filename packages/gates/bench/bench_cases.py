"""Bench test cases for ``promptfoo`` — the ~10 known member households (Functional §8).

The bench households are the operator's own seed files (MVP §5.1), so the bench and
``mip seed --kind member`` read the same list and cannot disagree about who is on it. Two
or three of the ten carry deliberately ambiguous names, because wrong-person rate is the
metric no public benchmark measures and the one that decides whether this is safe in front
of the salesperson.

Point ``MIP_BENCH_SEEDS`` at the directory holding them; it defaults to ``./households``
next to this file.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

SEED_DIR = Path(os.environ.get("MIP_BENCH_SEEDS", Path(__file__).parent / "households"))


def generate_bench_cases() -> list[dict[str, Any]]:
    """One promptfoo test case per seeded household.

    Only the six :class:`~mip_contracts.research.ResearchSeed` fields travel — the manual
    seed file collects more, and the seed builder narrows it (MVP §3.6, F9.10). The bench
    goes through the same builder rather than reading the file directly, so the narrowing
    is exercised on the bench too.
    """
    from mip_contracts.config import ManualSeedFile  # noqa: PLC0415 — operator-run path only

    try:
        import yaml
    except ModuleNotFoundError as exc:  # pragma: no cover - operator-run path
        raise RuntimeError(
            "the live bench needs PyYAML to read the seed files: `uv pip install pyyaml`"
        ) from exc

    if not SEED_DIR.is_dir():
        raise RuntimeError(
            f"no bench seed directory at {SEED_DIR}. Seed the ~10 known member households "
            "first (`mip seed <file> --kind member`) and point MIP_BENCH_SEEDS at them."
        )

    cases: list[dict[str, Any]] = []
    for path in sorted(SEED_DIR.glob("*.y*ml")):
        seed_file = ManualSeedFile.model_validate(yaml.safe_load(path.read_text()))
        person = seed_file.person
        cases.append(
            {
                "description": f"{path.stem}",
                "vars": {
                    "name": person.name,
                    "spouse_name": person.spouse_name or "unknown",
                    "municipality": person.municipality,
                    "age_band": person.age_band,
                    "occupation_hint": person.occupation_hint or "none",
                    "disambiguators": [d.value for d in person.disambiguators],
                },
            }
        )
    if not cases:
        raise RuntimeError(f"{SEED_DIR} holds no seed files; the bench has nothing to run")
    return cases
