"""Frozen fixture cohort for #596 (missing-aware six-dimension scoring).

See ``sixdim_cohort.py`` for the row-by-row rationale. This package intentionally has no
other modules yet — S1/S4/S5/#519/#622 import ``SIXDIM_COHORT`` and ``COHORT_INTENT`` from
here and nothing else.
"""

from __future__ import annotations

from .sixdim_cohort import AT, COHORT_INTENT, SIXDIM_COHORT

__all__ = ["AT", "COHORT_INTENT", "SIXDIM_COHORT"]
