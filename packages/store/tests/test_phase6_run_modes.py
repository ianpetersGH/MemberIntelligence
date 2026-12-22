"""Compatibility import for frozen Phase 6 exit tests.

The evaluation-mode test bodies live in ``test_evaluation_modes``.  The untouched
``test_phase6_exit.py`` imports its shared production fixture from this historical module,
so this shim preserves that frozen control without retaining phase-named test bodies.
"""

from test_evaluation_modes import _config, _scenario

__all__ = ["_config", "_scenario"]
